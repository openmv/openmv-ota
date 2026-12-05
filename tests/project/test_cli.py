"""Tests for the ``openmv-ota project`` CLI."""

from __future__ import annotations

import pytest

from openmv_ota.cli import main
from openmv_ota.project import project as proj


def _new(tmp_path, make_firmware, make_sdk, *extra, root="proj", repo=None):
    repo = repo or make_firmware()
    home = make_sdk()
    # OTA projects need a key passphrase; default to throwaway --dev unless the test set its own.
    if "--ota" in extra and "--dev" not in extra and "--key-passphrase-file" not in extra:
        extra = (*extra, "--dev")
    rc = main(["project", "new", str(tmp_path / root),
               "-f", str(repo), "-b", "OPENMV_N6", "-b", "OPENMV_AE3",
               "--sdk-home", str(home), "--allow-dirty", *extra])
    return rc, tmp_path / root, repo


def test_new_success(tmp_path, make_firmware, make_sdk, capsys):
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--product", "P", "--vendor", "V")
    assert rc == 0
    out = capsys.readouterr().out
    assert "firmware:    5.0.0" in out and "vela 5.0.0" in out
    assert "mode:        no OTA" in out
    assert (root / "openmv-ota.toml").exists()


def test_new_ota(tmp_path, make_firmware, make_sdk, capsys):
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota")
    assert rc == 0
    assert "mode:        OTA" in capsys.readouterr().out
    capsys.readouterr()
    assert main(["project", "show", str(root)]) == 0
    assert "mode:        OTA" in capsys.readouterr().out


def test_new_ota_watchdog(tmp_path, make_firmware, make_sdk, capsys):
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--watchdog")
    assert rc == 0 and "Watchdog on: device/openmv_wdt.py has ENABLED = True" in capsys.readouterr().out
    assert (root / "app" / "main.py").read_text() == proj._APP_MAIN_OTA_WDT
    assert "\nENABLED = True " in (root / "device" / "openmv_wdt.py").read_text()


def test_new_watchdog_without_ota_is_refused(tmp_path, make_firmware, make_sdk, capsys):
    rc, _root, _ = _new(tmp_path, make_firmware, make_sdk, "--watchdog")
    assert rc == 1 and "--watchdog arms the OTA app's watchdog" in capsys.readouterr().err


def test_new_ota_with_key_passphrase_file(tmp_path, make_firmware, make_sdk):
    pf = tmp_path / "kp"
    pf.write_text("my-real-passphrase")
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--key-passphrase-file", str(pf))
    assert rc == 0 and not (root / "keys" / ".dev-passphrase").exists()   # non-dev: no dev cache


def test_new_ota_requires_a_passphrase(tmp_path, make_firmware, make_sdk, capsys):
    repo, home = make_firmware(), make_sdk()
    rc = main(["project", "new", str(tmp_path / "p"), "-f", str(repo), "-b", "OPENMV_N6",
               "--sdk-home", str(home), "--allow-dirty", "--ota"])   # no --dev, no passphrase
    assert rc != 0 and "encrypted" in capsys.readouterr().err


def test_new_not_git(tmp_path, make_sdk, capsys):
    rc = main(["project", "new", str(tmp_path / "p"), "-f", str(tmp_path / "nope"),
               "-b", "OPENMV_N6", "--sdk-home", str(make_sdk())])
    assert rc == 2
    assert "not a git repository" in capsys.readouterr().err


def test_new_sdk_missing(tmp_path, make_firmware, capsys):
    rc = main(["project", "new", str(tmp_path / "p"), "-f", str(make_firmware()),
               "-b", "OPENMV_N6", "--sdk-home", str(tmp_path / "nosdk")])
    assert rc == 2
    assert "not installed" in capsys.readouterr().err


def test_new_existing_no_force(tmp_path, make_firmware, make_sdk, capsys):
    repo = make_firmware()
    _new(tmp_path, make_firmware, make_sdk, repo=repo)
    capsys.readouterr()
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    assert rc == 1
    assert "already exists" in capsys.readouterr().err


def test_new_force(tmp_path, make_firmware, make_sdk):
    repo = make_firmware()
    _new(tmp_path, make_firmware, make_sdk, repo=repo)
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--force", repo=repo)
    assert rc == 0


def test_new_ota_dev_skips_the_backup(tmp_path, make_firmware, make_sdk, capsys):
    # dev keys are disposable and their cached passphrase sits beside them, so a backup
    # would be effectively plaintext -- new skips it silently for --dev projects.
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota")   # _new defaults to --dev
    assert rc == 0
    assert not (root / "keys-backup.bin").exists()
    assert "backup" not in capsys.readouterr().out.lower()


def test_new_ota_always_backs_up_real_keys(tmp_path, make_firmware, make_sdk, capsys):
    pw = tmp_path / "pw.txt"
    pw.write_text("a strong passphrase")
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota",
                       "--key-passphrase-file", str(pw))
    assert rc == 0
    assert (root / "keys-backup.bin").exists()
    assert "MOVE IT OFF THIS MACHINE" in capsys.readouterr().out


def test_new_ota_backup_failure_warns_but_succeeds(tmp_path, make_firmware, make_sdk, capsys):
    # a backup that cannot be written shouldn't fail the project (it was created); just warn
    pw = tmp_path / "pw.txt"
    pw.write_text("a strong passphrase")
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "keys-backup.bin").mkdir()   # write_bytes() will fail on a directory
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota",
                       "--key-passphrase-file", str(pw))
    assert rc == 0 and (root / "openmv-ota.toml").exists()
    assert "key backup skipped" in capsys.readouterr().err


def test_new_ota_missing_passphrase_file(tmp_path, make_firmware, make_sdk, capsys):
    rc, _root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota",
                        "--key-passphrase-file", str(tmp_path / "nope.txt"))
    assert rc == 2 and "can't read passphrase file" in capsys.readouterr().err


def test_new_ota_empty_passphrase_file(tmp_path, make_firmware, make_sdk, capsys):
    pw = tmp_path / "pw.txt"
    pw.write_text("   \n")
    rc, _root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota",
                        "--key-passphrase-file", str(pw))
    assert rc == 2 and "is empty" in capsys.readouterr().err


def test_new_force_warns_key_regeneration(tmp_path, make_firmware, make_sdk, capsys):
    repo = make_firmware()
    _new(tmp_path, make_firmware, make_sdk, "--ota", repo=repo)
    capsys.readouterr()
    root = tmp_path / "proj"
    keys = sorted(p for p in (root / "keys").rglob("*") if p.is_file())
    before = {p: p.read_bytes() for p in keys}
    assert before
    # --force rewrites the project's files and keeps its keys: replacing them ends every
    # update to a fleet that trusts them, and is asked for by name
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--force", repo=repo)
    assert rc == 0
    said = capsys.readouterr()
    assert "REJECT" not in said.err and "Kept the project's signing keys" in said.out
    assert "Provisioned" not in said.out
    assert {p: p.read_bytes() for p in keys} == before
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--force", "--new-keys", repo=repo)
    assert rc == 0
    assert "REJECT updates signed by the new ones" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in keys if p.exists()} != before
    # keys with no config to say which is current: not guessed at
    (root / "openmv-ota.toml").write_text("")
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--force", repo=repo)
    assert rc == 1 and "pass --new-keys" in capsys.readouterr().err
    # another project's keys in place of these is the same replacement, asked for the same way
    rc, other, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", root="other", repo=repo)
    assert rc == 0
    capsys.readouterr()
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--force", "--keys-from",
                    str(other), repo=repo)
    assert rc == 1 and "already holds signing keys" in capsys.readouterr().err
    # ...and a project with keys is an OTA project: rewritten without --ota, its config
    # forgot which key signs
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--force", repo=repo)
    assert rc == 1 and "pass --ota" in capsys.readouterr().err
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--new-keys", root="plain", repo=repo)
    assert rc == 1 and "goes with --ota" in capsys.readouterr().err
    (root / "openmv-ota.toml").unlink()                         # ...or no config at all
    rc, _, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", repo=repo)
    assert rc == 1 and "pass --new-keys" in capsys.readouterr().err


# --- keys backup / restore ---------------------------------------------------

def _new_real_keys(tmp_path, make_firmware, make_sdk):
    """A non-dev OTA project (real passphrase-encrypted keys), whose backup is allowed."""
    pw = tmp_path / "kp.txt"
    pw.write_text("vault passphrase")
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota",
                       "--key-passphrase-file", str(pw))
    assert rc == 0
    return root


def test_new_keys_keep_the_backup_of_the_keys_they_replace(tmp_path, make_firmware, make_sdk,
                                                           capsys):
    """`--force --new-keys` makes new keys; the backup of the old ones, the only way left to
    update the fleet that trusts them, moves into keys/private/ (git-ignored), never over."""
    pw = tmp_path / "kp.txt"
    pw.write_text("vault passphrase")
    rc, root, repo = _new(tmp_path, make_firmware, make_sdk, "--ota", "--key-passphrase-file", str(pw))
    old = (root / "keys-backup.bin").read_bytes()
    assert main(["project", "keys", "backup", str(root)]) == 0      # the same keys: in place
    assert not list((root / "keys" / "private").glob("keys-backup-*.bin"))
    capsys.readouterr()
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota", "--force",
                       "--new-keys", "--key-passphrase-file", str(pw), repo=repo)
    assert rc == 0
    (kept,) = (root / "keys" / "private").glob("keys-backup-*.bin")
    assert kept.read_bytes() == old and (root / "keys-backup.bin").read_bytes() != old
    assert "kept as %s" % kept in capsys.readouterr().out
    assert "keys/private/" in (root / ".gitignore").read_text()


def test_two_backups_replaced_in_one_second_are_both_kept(tmp_path, make_firmware, make_sdk,
                                                          monkeypatch):
    import time

    from openmv_ota.project import project as proj
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    monkeypatch.setattr(time, "strftime", lambda fmt: "20261128T000000")
    private = root / "keys" / "private"
    (private / "keys-backup-20261128T000000.bin").write_bytes(b"the first one")
    (root / "keys-backup.bin").write_bytes(b"another set of keys")
    kept = []
    proj.backup_private_keys(root, on_kept=kept.append)
    assert kept == [private / "keys-backup-20261128T000000-2.bin"]
    assert kept[0].read_bytes() == b"another set of keys"
    assert (private / "keys-backup-20261128T000000.bin").read_bytes() == b"the first one"


def test_keys_backup_and_restore_roundtrip(tmp_path, make_firmware, make_sdk, capsys):
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    capsys.readouterr()
    assert main(["project", "keys", "backup", str(root)]) == 0
    assert "MOVE IT OFF THIS MACHINE" in capsys.readouterr().out
    backup = root / "keys-backup.bin"
    assert backup.exists()

    # wipe the private keys, then restore them from the backup: the PEMs inside are archived
    # exactly as they sit on disk, already encrypted at rest, and each is opened with the
    # passphrase and checked against the project's public keys before any is written.
    private = proj.ProjectPaths(root).private_keys_dir
    saved = {p.name: p.read_bytes() for p in private.glob("*.pem")}
    for p in private.glob("*.pem"):
        p.unlink()
    rc = main(["project", "keys", "restore", "--key-passphrase-file", str(tmp_path / "kp.txt"),
               str(backup), str(root)])
    out = capsys.readouterr().out
    assert rc == 0 and "checked against this project's public keys" in out
    assert "Not restored" not in out
    assert {p.name: p.read_bytes() for p in private.glob("*.pem")} == saved


def test_keys_restore_writes_nothing_unless_every_key_opens(tmp_path, make_firmware, make_sdk,
                                                            capsys):
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    main(["project", "keys", "backup", str(root)])
    private = proj.ProjectPaths(root).private_keys_dir
    for p in private.glob("*.pem"):
        p.unlink()
    wrong = tmp_path / "wrong.txt"
    wrong.write_text("not the passphrase")
    capsys.readouterr()
    rc = main(["project", "keys", "restore", "--key-passphrase-file", str(wrong),
               str(root / "keys-backup.bin"), str(root)])
    err = capsys.readouterr().err
    assert rc == 1 and "does not open with this project's passphrase; nothing restored" in err
    assert list(private.glob("*.pem")) == []


def test_keys_restore_refuses_another_projects_keys(tmp_path, make_firmware, make_sdk, capsys):
    """A well-named archive of other keys overwrote this project's in place."""
    from openmv_ota.ota.algorithms import ES256, algorithm_for
    from openmv_ota.ota.keys import generate_private_key, private_key_pem
    from openmv_ota.project import keybackup
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    private = proj.ProjectPaths(root).private_keys_dir
    files = {p.name: p.read_bytes() for p in private.glob("*.pem")}
    name = sorted(n for n in files if n.startswith("ota-"))[0]
    files[name] = private_key_pem(generate_private_key(algorithm_for(ES256)), "vault passphrase")
    (tmp_path / "theirs.bin").write_bytes(keybackup.pack_keys(files))  # opens, but not ours
    before = {p.name: p.read_bytes() for p in private.iterdir()}
    capsys.readouterr()
    rc = main(["project", "keys", "restore", "--key-passphrase-file", str(tmp_path / "kp.txt"),
               str(tmp_path / "theirs.bin"), str(root)])
    assert rc == 1 and "%s in the backup is not the key this project records" % name \
        in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in private.iterdir()} == before


def test_keys_restore_skips_a_key_the_project_records_nothing_for(tmp_path, make_firmware,
                                                                  make_sdk, capsys):
    from openmv_ota.project import keybackup
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    private = proj.ProjectPaths(root).private_keys_dir
    files = {p.name: p.read_bytes() for p in private.glob("*.pem")}
    files["issuer-beef.pem"] = b"an issuer since replaced"
    (tmp_path / "old.bin").write_bytes(keybackup.pack_keys(files))
    capsys.readouterr()
    rc = main(["project", "keys", "restore", "--key-passphrase-file", str(tmp_path / "kp.txt"),
               str(tmp_path / "old.bin"), str(root)])
    out = capsys.readouterr().out
    assert rc == 0 and "Not restored (this project records no such key): issuer-beef.pem" in out
    assert not (private / "issuer-beef.pem").exists()


def test_keys_restore_checks_the_payload_keys_open(tmp_path, make_firmware, make_sdk, capsys):
    from openmv_ota.project import keybackup
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    (tmp_path / "bad.bin").write_bytes(keybackup.pack_keys({"payload-keys.bin": b"junk"}))
    rc = main(["project", "keys", "restore", "--key-passphrase-file", str(tmp_path / "kp.txt"),
               str(tmp_path / "bad.bin"), str(root)])
    assert rc != 0 and "payload key file" in capsys.readouterr().err


def test_keys_backup_refuses_dev_projects(tmp_path, make_firmware, make_sdk, capsys):
    _rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota")   # --dev by default
    rc = main(["project", "keys", "backup", str(root)])
    assert rc == 1 and "refusing to back up a --dev project" in capsys.readouterr().err


def test_keys_backup_no_keys_errors(tmp_path, make_firmware, make_sdk, capsys):
    _rc, root, _ = _new(tmp_path, make_firmware, make_sdk)   # non-OTA -> no private keys
    rc = main(["project", "keys", "backup", str(root)])
    assert rc == 1 and "no private keys" in capsys.readouterr().err


def test_keys_restore_corrupt_backup(tmp_path, make_firmware, make_sdk, capsys):
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    main(["project", "keys", "backup", str(root)])
    backup = root / "keys-backup.bin"
    blob = bytearray(backup.read_bytes())
    blob[-1] ^= 0xFF                                          # flip a payload byte
    backup.write_bytes(bytes(blob))
    capsys.readouterr()
    rc = main(["project", "keys", "restore", str(backup), str(root)])
    assert rc == 2 and "corrupt key backup" in capsys.readouterr().err


def test_keys_restore_missing_backup(tmp_path, make_firmware, make_sdk, capsys):
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    rc = main(["project", "keys", "restore", str(tmp_path / "nope.bin"), str(root)])
    assert rc == 2 and "can't read backup" in capsys.readouterr().err


# --- keys rewrap ---------------------------------------------------------------

def _keys_on_disk(root, passphrase):
    """{file name: (KDF rounds, the key inside)} for every PEM in keys/private."""
    from cryptography.hazmat.primitives import serialization

    from openmv_ota.ota.keys import load_private_key_pem, pem_kdf_rounds
    out = {}
    for p in sorted(proj.ProjectPaths(root).private_keys_dir.glob("*.pem")):
        key = load_private_key_pem(p.read_bytes(), passphrase)
        out[p.name] = (pem_kdf_rounds(p.read_bytes()), key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
    return out


def test_keys_rewrap_re_encrypts_keys_written_at_fewer_rounds(tmp_path, make_firmware, make_sdk,
                                                              capsys, monkeypatch):
    """Keys minted before 2026-11 sit at the library's 2048 rounds. `rewrap` writes them again at
    the tool's count, the same keys under the same passphrase, and the backup with them: the old
    backup is those keys at the old count, so it is replaced, not kept beside them."""
    from openmv_ota.ota import keys as K
    from openmv_ota.project import keybackup
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)       # written at 1000 rounds
    before = _keys_on_disk(root, "vault passphrase")
    monkeypatch.setattr(K, "KDF_ROUNDS", 2000)                     # ...which is now too few
    capsys.readouterr()
    assert main(["project", "keys", "status", str(root)]) == 0
    assert "(%d at the old KDF rounds: `project keys rewrap`)" % len(before) in \
        capsys.readouterr().out

    assert main(["project", "keys", "rewrap", "--key-passphrase-file",
                 str(tmp_path / "kp.txt"), str(root)]) == 0
    out = capsys.readouterr().out
    assert "Re-encrypted %d private key(s) at 2000 PBKDF2 rounds" % len(before) in out
    assert "Replace every copy of the old backup" in out and "kept as" not in out
    after = _keys_on_disk(root, "vault passphrase")
    assert {n: r for n, (r, _k) in after.items()} == {n: 2000 for n in before}
    assert {n: k for n, (_r, k) in after.items()} == {n: k for n, (_r, k) in before.items()}
    private = proj.ProjectPaths(root).private_keys_dir
    backed = keybackup.unpack_keys((root / "keys-backup.bin").read_bytes())
    assert all(backed[p.name] == p.read_bytes() for p in private.glob("*.pem"))
    assert not list(private.glob("keys-backup-*.bin"))

    assert main(["project", "keys", "rewrap", str(root)]) == 0     # nothing left: no passphrase
    assert "already at 2000 PBKDF2 rounds" in capsys.readouterr().out
    assert main(["project", "keys", "status", str(root)]) == 0
    assert "old KDF rounds" not in capsys.readouterr().out


def test_a_project_with_no_private_keys_has_none_to_rewrap(tmp_path):
    from openmv_ota.project import keys as keys_mod
    assert keys_mod.weak_key_files(tmp_path) == []


def test_keys_rewrap_writes_nothing_unless_every_key_opens(tmp_path, make_firmware, make_sdk,
                                                           capsys, monkeypatch):
    from openmv_ota.ota import keys as K
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    private = proj.ProjectPaths(root).private_keys_dir
    saved = {p.name: p.read_bytes() for p in private.glob("*.pem")}
    monkeypatch.setattr(K, "KDF_ROUNDS", 2000)
    wrong = tmp_path / "wrong.txt"
    wrong.write_text("not the passphrase")
    rc = main(["project", "keys", "rewrap", "--key-passphrase-file", str(wrong), str(root)])
    assert rc == 1 and "doesn't open with this passphrase: no key was rewritten" in \
        capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in private.glob("*.pem")} == saved


def test_keys_rewrap_of_a_dev_project_writes_no_backup(tmp_path, make_firmware, make_sdk, capsys,
                                                       monkeypatch):
    from openmv_ota.ota import keys as K
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk, "--ota")  # --dev
    assert rc == 0
    monkeypatch.setattr(K, "KDF_ROUNDS", 2000)
    capsys.readouterr()
    assert main(["project", "keys", "rewrap", str(root)]) == 0
    out = capsys.readouterr().out
    assert "Re-encrypted" in out and "Rewrote" not in out
    assert not (root / "keys-backup.bin").exists()


@pytest.mark.parametrize("old", ["junk", "other keys", "another key", "other payload keys"])
def test_keys_rewrap_keeps_a_backup_of_other_keys(tmp_path, make_firmware, make_sdk, capsys,
                                                  monkeypatch, old):
    """Only a backup of the very keys rewrapped is replaced; anything else is kept, as
    `keys backup` keeps it."""
    from openmv_ota.ota import ES256, algorithm_for
    from openmv_ota.ota import keys as K
    from openmv_ota.project import keybackup
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    files = keybackup.unpack_keys((root / "keys-backup.bin").read_bytes())
    pem = next(n for n in files if n.endswith(".pem"))
    blob = {
        "junk": b"not a backup",
        "other keys": keybackup.pack_keys({pem: files[pem]}),
        "another key": keybackup.pack_keys({**files, pem: K.private_key_pem(
            K.generate_private_key(algorithm_for(ES256)), "vault passphrase")}),
        "other payload keys": keybackup.pack_keys({**files, "payload-keys.bin": b"other"}),
    }[old]
    (root / "keys-backup.bin").write_bytes(blob)
    monkeypatch.setattr(K, "KDF_ROUNDS", 2000)
    capsys.readouterr()
    assert main(["project", "keys", "rewrap", "--key-passphrase-file",
                 str(tmp_path / "kp.txt"), str(root)]) == 0
    (kept,) = proj.ProjectPaths(root).private_keys_dir.glob("keys-backup-*.bin")
    assert kept.read_bytes() == blob and "kept as %s" % kept in capsys.readouterr().out


def test_a_backup_whose_key_does_not_open_is_not_the_same_keys(tmp_path, make_firmware, make_sdk):
    from openmv_ota.project import keybackup
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    files = keybackup.unpack_keys((root / "keys-backup.bin").read_bytes())
    pem = next(n for n in files if n.endswith(".pem"))
    other = keybackup.pack_keys({**files, pem: b"-----BEGIN ENCRYPTED PRIVATE KEY-----"})
    assert proj._same_keys(other, files, "vault passphrase") is False
    assert proj._same_keys(keybackup.pack_keys(files), files, "vault passphrase") is True


def test_show(tmp_path, make_firmware, make_sdk, capsys):
    _, root, _ = _new(tmp_path, make_firmware, make_sdk)
    capsys.readouterr()
    assert main(["project", "show", str(root)]) == 0
    assert "micropython: 1.28.0" in capsys.readouterr().out


def test_show_json(tmp_path, make_firmware, make_sdk, capsys):
    _, root, _ = _new(tmp_path, make_firmware, make_sdk)
    capsys.readouterr()
    assert main(["project", "show", str(root), "--json"]) == 0
    assert '"lock_schema_version": 1' in capsys.readouterr().out


def test_show_no_lock(tmp_path, capsys):
    rc = main(["project", "show", str(tmp_path)])
    assert rc == 2
    assert "no openmv-ota.lock.json" in capsys.readouterr().err


def test_status_in_sync(tmp_path, make_firmware, make_sdk, capsys):
    repo = make_firmware()
    _, root, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    capsys.readouterr()
    assert main(["project", "status", str(root), "-f", str(repo)]) == 0
    assert "in sync" in capsys.readouterr().out


def test_status_drift(tmp_path, make_firmware, make_sdk, git_cmd, capsys):
    repo = make_firmware()
    _, root, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "x.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "c2")
    capsys.readouterr()
    rc = main(["project", "status", str(root), "-f", str(repo)])
    assert rc == 1
    assert "drift detected" in capsys.readouterr().out


def test_status_quiet(tmp_path, make_firmware, make_sdk, git_cmd, capsys):
    repo = make_firmware()
    _, root, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "x.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "c2")
    capsys.readouterr()
    assert main(["project", "status", str(root), "-f", str(repo), "-q"]) == 1
    assert capsys.readouterr().out == ""


def test_status_no_checkout(tmp_path, make_firmware, make_sdk, capsys):
    _, root, _ = _new(tmp_path, make_firmware, make_sdk)
    proj.ProjectPaths(root).local.unlink()
    rc = main(["project", "status", str(root)])
    assert rc == 2
    assert "no firmware checkout" in capsys.readouterr().err


def test_sync(tmp_path, make_firmware, make_sdk, capsys):
    repo = make_firmware()
    _, root, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    capsys.readouterr()
    rc = main(["project", "sync", str(root), "-f", str(repo), "--sdk-home", str(make_sdk()),
               "--allow-dirty"])
    assert rc == 0
    assert "Re-locked" in capsys.readouterr().out


def test_sync_error(tmp_path, make_firmware, make_sdk, capsys):
    _, root, _ = _new(tmp_path, make_firmware, make_sdk)
    proj.ProjectPaths(root).local.unlink()
    rc = main(["project", "sync", str(root)])
    assert rc == 2
    assert "no firmware checkout" in capsys.readouterr().err


def test_setup_cli(tmp_path, make_firmware, make_sdk, monkeypatch, capsys):
    _, root, _ = _new(tmp_path, make_firmware, make_sdk)
    proj.ProjectPaths(root).local.unlink()
    monkeypatch.setattr(proj.gitrepo, "is_git_repo", lambda d: False)
    monkeypatch.setattr(proj.gitrepo, "clone", lambda r, d, commit=None: d.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(proj.gitrepo, "submodule_update", lambda d: None)
    rc = main(["project", "setup", str(root), "--cache", str(tmp_path / "cache"), "--no-install-sdk"])
    assert rc == 0
    assert "Firmware ready" in capsys.readouterr().out
    assert proj.ProjectPaths(root).local.exists()


def test_setup_cli_error(tmp_path, capsys):
    rc = main(["project", "setup", str(tmp_path)])
    assert rc == 2
    assert "no openmv-ota.lock.json" in capsys.readouterr().err


def test_verify_cli_pass(tmp_path, make_firmware, make_sdk, capsys):
    repo = make_firmware()
    _, root, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    capsys.readouterr()
    assert main(["project", "verify", str(root), "-f", str(repo)]) == 0
    assert "verified" in capsys.readouterr().out


def test_verify_cli_fail(tmp_path, make_firmware, make_sdk, git_cmd, capsys):
    repo = make_firmware()
    _, root, _ = _new(tmp_path, make_firmware, make_sdk, repo=repo)
    (repo / "x.txt").write_text("x")
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-q", "-m", "c2")
    capsys.readouterr()
    rc = main(["project", "verify", str(root), "-f", str(repo)])
    assert rc == 1
    assert "verification failed" in capsys.readouterr().err


def test_verify_cli_error(tmp_path, capsys):
    rc = main(["project", "verify", str(tmp_path)])
    assert rc == 2
    assert "no openmv-ota.lock.json" in capsys.readouterr().err


def _new_ota(tmp_path, make_firmware, make_sdk, capsys):
    rc, root, repo = _new(tmp_path, make_firmware, make_sdk, "--ota",
                          "--ota-keys", "4", "--factory-keys", "2")
    assert rc == 0
    capsys.readouterr()  # drain `new` output
    return root, repo


def test_keys_status(tmp_path, make_firmware, make_sdk, capsys):
    root, _ = _new_ota(tmp_path, make_firmware, make_sdk, capsys)
    assert main(["project", "keys", "status", str(root)]) == 0
    out = capsys.readouterr().out
    assert "signing key:" in out and "ota pool:" in out


def test_keys_rotate(tmp_path, make_firmware, make_sdk, capsys):
    root, _ = _new_ota(tmp_path, make_firmware, make_sdk, capsys)
    assert main(["project", "keys", "rotate", str(root)]) == 0
    assert "0x0100 -> 0x0101" in capsys.readouterr().out


def test_keys_revoke_unrevoke(tmp_path, make_firmware, make_sdk, capsys):
    root, _ = _new_ota(tmp_path, make_firmware, make_sdk, capsys)
    assert main(["project", "keys", "revoke", "0x0102", str(root)]) == 0
    assert "Revoked key 0x0102" in capsys.readouterr().out
    assert main(["project", "keys", "unrevoke", "0x0102", str(root)]) == 0
    assert "Unrevoked key 0x0102" in capsys.readouterr().out


def test_keys_revoke_current_signer_warns(tmp_path, make_firmware, make_sdk, capsys):
    root, _ = _new_ota(tmp_path, make_firmware, make_sdk, capsys)
    assert main(["project", "keys", "revoke", "0x0100", str(root)]) == 0
    assert "current signing key" in capsys.readouterr().err


def test_keys_status_non_ota_errors(tmp_path, make_firmware, make_sdk, capsys):
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk)  # non-OTA project
    assert rc == 0
    capsys.readouterr()
    assert main(["project", "keys", "status", str(root)]) != 0
    assert "not an OTA project" in capsys.readouterr().err


def test_keys_mutations_require_ota(tmp_path, make_firmware, make_sdk, capsys):
    rc, root, _ = _new(tmp_path, make_firmware, make_sdk)  # non-OTA
    assert rc == 0
    capsys.readouterr()
    assert main(["project", "keys", "rotate", str(root)]) != 0
    assert main(["project", "keys", "revoke", "0x0100", str(root)]) != 0
    assert main(["project", "keys", "unrevoke", "0x0100", str(root)]) != 0
    assert "not an OTA project" in capsys.readouterr().err


def test_keys_revoke_idempotent_and_unrevoke_noop(tmp_path, make_firmware, make_sdk, capsys):
    root, _ = _new_ota(tmp_path, make_firmware, make_sdk, capsys)
    assert main(["project", "keys", "revoke", "0x0102", str(root)]) == 0
    capsys.readouterr()
    assert main(["project", "keys", "revoke", "0x0102", str(root)]) == 0  # again
    assert "already revoked" in capsys.readouterr().out
    assert main(["project", "keys", "unrevoke", "0x0103", str(root)]) == 0  # never revoked
    assert "is not revoked" in capsys.readouterr().out


def test_help_never_mentions_the_retired_golden_image(capsys):
    """v2 dropped the golden image (A/B slots, single-image mode, firmware-resident
    recovery); help that still promises one describes a layout that no longer exists."""
    import pytest

    for argv in (["project", "new", "--help"], ["build", "verify", "--help"],
                 ["flash", "erase", "--help"]):
        with pytest.raises(SystemExit):
            main(argv)
        out = capsys.readouterr().out
        assert "golden" not in out.lower(), argv
    with pytest.raises(SystemExit):
        main(["project", "new", "--help"])
    assert "A/B slots" in " ".join(capsys.readouterr().out.split())   # however it wraps


def test_keys_restore_takes_a_desk_key_back(tmp_path, make_firmware, make_sdk, capsys):
    from openmv_ota.project import desk_keys
    root = _new_real_keys(tmp_path, make_firmware, make_sdk)
    entry = desk_keys.create(root, "bench", "vault passphrase")
    main(["project", "keys", "backup", str(root)])
    pem = proj.ProjectPaths(root).private_keys_dir / ("desk-%04x.pem" % entry.key_id)
    saved = pem.read_bytes()
    pem.unlink()
    capsys.readouterr()
    rc = main(["project", "keys", "restore", "--key-passphrase-file", str(tmp_path / "kp.txt"),
               str(root / "keys-backup.bin"), str(root)])
    assert rc == 0 and pem.name in capsys.readouterr().out
    assert pem.read_bytes() == saved

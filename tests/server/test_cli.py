"""`openmv-ota server` CLI: the check preflight + graceful degradation."""

from __future__ import annotations

from openmv_ota.cli import main
from openmv_ota.server import _extras
from openmv_ota.server import cli as server_cli
from openmv_ota.server.errors import ServerError
from openmv_ota.server.scopes import SCOPES


def _clear(monkeypatch):
    for k in ("OPENMV_OTA_SWD_IDS_VERIFY_URL", "OPENMV_OTA_SWD_IDS_VERIFY_TOKEN",
              "OPENMV_OTA_STORAGE_BACKEND", "OPENMV_OTA_STORAGE_LOCATION"):
        monkeypatch.delenv(k, raising=False)


def test_server_no_subcommand_returns_help(capsys):
    assert main(["server"]) == 1


def test_check_ok(monkeypatch, capsys):
    _clear(monkeypatch)
    monkeypatch.setenv("OPENMV_OTA_SWD_IDS_VERIFY_URL", "https://swd/api/ota/verify")
    monkeypatch.setenv("OPENMV_OTA_SWD_IDS_VERIFY_TOKEN", "S3CR3T-value")
    assert main(["server", "check"]) == 0
    out = capsys.readouterr().out
    assert "ok" in out and "swd_ids_verify_token = ***" in out and "S3CR3T-value" not in out


def test_check_missing_settings(monkeypatch, capsys):
    _clear(monkeypatch)
    monkeypatch.setenv("OPENMV_OTA_STORAGE_BACKEND", "s3")     # s3 without a bucket
    assert main(["server", "check"]) == 2
    assert "missing required settings" in capsys.readouterr().err


def test_check_requires_server_extra(monkeypatch, capsys):
    monkeypatch.setattr(_extras, "require_server_extra",
                        lambda *a, **k: (_ for _ in ()).throw(ServerError("need extra", 2)))
    assert main(["server", "check"]) == 2
    assert "need extra" in capsys.readouterr().err


def _db(tmp_path):
    return "sqlite:///" + str(tmp_path / "ota.db")


def _store(tmp_path):
    from openmv_ota.server.metastore import SqliteMetadataStore
    return SqliteMetadataStore(str(tmp_path / "ota.db"))


def test_migrate_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "migrate"]) == 0
    assert "migrated to schema v" in capsys.readouterr().out


def test_init_cli_seeds_and_keeps_salt(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.delenv("OPENMV_OTA_CAPABILITY_SECRET", raising=False)
    assert main(["server", "init"]) == 0
    assert "initialized (schema v" in capsys.readouterr().out
    s = _store(tmp_path)
    salt = s.get_meta("capability_secret")
    s.close()
    assert salt and len(salt) == 32                  # secrets.token_hex(16)
    assert main(["server", "init"]) == 0             # idempotent: salt not regenerated
    s2 = _store(tmp_path)
    assert s2.get_meta("capability_secret") == salt
    s2.close()


def test_init_uses_configured_salt(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.setenv("OPENMV_OTA_CAPABILITY_SECRET", "fixed-salt")
    assert main(["server", "init"]) == 0
    s = _store(tmp_path)
    assert s.get_meta("capability_secret") == "fixed-salt"
    s.close()


def test_migrate_requires_extra(monkeypatch, capsys):
    monkeypatch.setattr(_extras, "require_server_extra",
                        lambda *a, **k: (_ for _ in ()).throw(ServerError("need extra", 2)))
    assert main(["server", "migrate"]) == 2
    assert "need extra" in capsys.readouterr().err


def test_init_requires_extra(monkeypatch, capsys):
    monkeypatch.setattr(_extras, "require_server_extra",
                        lambda *a, **k: (_ for _ in ()).throw(ServerError("need extra", 2)))
    assert main(["server", "init"]) == 2
    assert "need extra" in capsys.readouterr().err


def test_run_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.setenv("OPENMV_OTA_STORAGE_LOCATION", str(tmp_path / "blobs"))
    served: dict = {}
    monkeypatch.setattr(server_cli, "_serve",
                        lambda app, host, port, proxies: served.update(
                            app=app, host=host, port=port, proxies=proxies))
    assert main(["server", "run", "--host", "127.0.0.1", "--port", "1234"]) == 0
    assert served["host"] == "127.0.0.1" and served["port"] == 1234 and served["app"] is not None
    assert served["proxies"] == "127.0.0.1"                 # default trusted-proxy setting threads through


def test_run_requires_extra(monkeypatch, capsys):
    monkeypatch.setattr(_extras, "require_server_extra",
                        lambda *a, **k: (_ for _ in ()).throw(ServerError("need extra", 2)))
    assert main(["server", "run"]) == 2
    assert "need extra" in capsys.readouterr().err


def test_token_issue_list_revoke(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "token", "issue", "--name", "ci", "--scope", "publish"]) == 0
    out = capsys.readouterr()
    token = out.out.strip()
    assert token and "store it now" in out.err
    s = _store(tmp_path)
    t = s.get_token(hash_token(token))
    assert t["name"] == "ci" and t["scopes"] == ["publish", "manage", "observe"]   # the ladder
    thash = t["token_hash"]
    s.close()
    assert main(["server", "token", "list"]) == 0
    listed = capsys.readouterr().out
    assert thash[:16] in listed and "ci" in listed and "publish" in listed
    # a live name can't be reused
    assert main(["server", "token", "issue", "--name", "ci"]) == 2
    assert "already in use" in capsys.readouterr().err
    # by the start of the hash, which is what `token list` prints: given that, it used to
    # match no token, revoke nothing, and say "revoked"
    assert main(["server", "token", "revoke", "0" * 16 + "zz"]) == 1
    assert "no token's hash starts with" in capsys.readouterr().err
    assert main(["server", "token", "revoke", ""]) == 1
    capsys.readouterr()
    assert main(["server", "token", "revoke", thash[:16]]) == 0
    assert "revoked %s" % thash in capsys.readouterr().out
    s = _store(tmp_path)
    assert s.get_token(thash)["revoked"]
    s.close()
    assert main(["server", "token", "issue", "--name", "ci"]) == 0   # freed by the revoke
    capsys.readouterr()
    s2 = _store(tmp_path)
    assert s2.get_token(thash)["revoked"] == 1
    s2.close()


def test_token_issue_default_scopes(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "token", "issue", "--name", "full"]) == 0
    token = capsys.readouterr().out.strip()
    s = _store(tmp_path)
    assert s.get_token(hash_token(token))["scopes"] == list(SCOPES)
    s.close()


def test_token_issue_with_account(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "token", "issue", "--name", "scoped", "--account-id", "acct_x"]) == 0
    token = capsys.readouterr().out.strip()
    s = _store(tmp_path)
    assert s.get_token(hash_token(token))["account_id"] == "acct_x"
    s.close()


def test_account_create_and_list(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "account", "create", "--name", "DroneCo"]) == 0
    out = capsys.readouterr()
    assert "account created" in out.err and "store it now" in out.err
    account_id, token = out.out.strip().split()
    assert account_id.startswith("acct_")
    s = _store(tmp_path)
    assert s.get_account(account_id)["name"] == "DroneCo"
    tok = s.get_token(hash_token(token))
    assert tok["account_id"] == account_id and tok["scopes"] == list(SCOPES)
    s.close()
    assert main(["server", "account", "list"]) == 0
    listed = capsys.readouterr().out
    assert account_id in listed and "DroneCo" in listed


def test_token_rotate_and_list_account(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "token", "issue", "--name", "ci", "--account-id", "acctA"]) == 0
    token = capsys.readouterr().out.strip()
    s = _store(tmp_path)
    th = hash_token(token)
    s.close()
    assert main(["server", "token", "list"]) == 0
    assert "acctA" in capsys.readouterr().out                   # the account column now shows
    assert main(["server", "token", "rotate", th]) == 0
    new = capsys.readouterr().out.strip()
    s2 = _store(tmp_path)
    assert s2.get_token(th)["revoked"] == 1                     # old revoked
    fresh = s2.get_token(hash_token(new))
    assert fresh["revoked"] == 0 and fresh["account_id"] == "acctA"   # replacement keeps the account
    s2.close()
    assert main(["server", "token", "rotate", "nope"]) == 1
    assert "no token's hash starts with nope" in capsys.readouterr().err


def test_account_lifecycle_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "account", "create", "--name", "DroneCo"]) == 0
    account_id = capsys.readouterr().out.strip().split()[0]
    assert main(["server", "account", "rename", "--account-id", account_id, "--name", "New"]) == 0
    assert "renamed" in capsys.readouterr().out
    assert main(["server", "account", "deactivate", "--account-id", account_id]) == 0
    assert "deactivated" in capsys.readouterr().out
    s = _store(tmp_path)
    assert s.get_account(account_id)["active"] == 0
    s.close()
    assert main(["server", "account", "list"]) == 0
    assert "(inactive)" in capsys.readouterr().out
    assert main(["server", "account", "activate", "--account-id", account_id]) == 0
    assert "activated" in capsys.readouterr().out
    assert main(["server", "account", "rename", "--account-id", "ghost", "--name", "x"]) == 1   # missing -> 1
    assert "no such account" in capsys.readouterr().err
    assert main(["server", "account", "deactivate", "--account-id", "ghost"]) == 1              # shared 404 guard
    assert "no such account" in capsys.readouterr().err


def test_account_name_validation_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "account", "create", "--name", "  "]) == 1
    assert "must not be empty" in capsys.readouterr().err
    assert main(["server", "account", "create", "--name", "DroneCo"]) == 0
    account_id = capsys.readouterr().out.strip().split()[0]
    assert main(["server", "account", "create", "--name", "droneco"]) == 1   # case-insensitive dup
    assert "already exists" in capsys.readouterr().err
    assert main(["server", "account", "rename", "--account-id", account_id, "--name", " "]) == 1
    assert "must not be empty" in capsys.readouterr().err
    s = _store(tmp_path)
    s.add_account("acctX", "LockCo")
    s.close()
    assert main(["server", "account", "rename", "--account-id", "acctX", "--name", "DroneCo"]) == 1   # dup
    assert "already exists" in capsys.readouterr().err
    assert main(["server", "account", "rename", "--account-id", "acctX", "--name", "LockCo"]) == 0    # self ok
    assert "renamed" in capsys.readouterr().out


def test_account_no_subcommand(capsys):
    assert main(["server", "account"]) == 1


def test_account_requires_extra(monkeypatch, capsys):
    monkeypatch.setattr(_extras, "require_server_extra",
                        lambda *a, **k: (_ for _ in ()).throw(ServerError("need extra", 2)))
    assert main(["server", "account", "create", "--name", "x"]) == 2
    assert main(["server", "account", "list"]) == 2
    assert main(["server", "account", "rename", "--account-id", "a", "--name", "x"]) == 2
    assert main(["server", "account", "deactivate", "--account-id", "a"]) == 2
    assert main(["server", "account", "activate", "--account-id", "a"]) == 2
    assert main(["server", "account", "delete", "--account-id", "a", "--yes"]) == 2
    assert "need extra" in capsys.readouterr().err


def test_token_no_subcommand(capsys):
    assert main(["server", "token"]) == 1


def test_token_requires_extra(monkeypatch, capsys):
    monkeypatch.setattr(_extras, "require_server_extra",
                        lambda *a, **k: (_ for _ in ()).throw(ServerError("need extra", 2)))
    assert main(["server", "token", "issue", "--name", "x"]) == 2
    assert main(["server", "token", "revoke", "abc"]) == 2
    assert main(["server", "token", "list"]) == 2
    assert main(["server", "token", "rotate", "abc"]) == 2
    assert "need extra" in capsys.readouterr().err


def test_init_seeds_generated_bootstrap_token(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.delenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", raising=False)
    assert main(["server", "init"]) == 0
    err = capsys.readouterr().err
    assert "admin bootstrap token" in err
    token = err.split("admin bootstrap token (store it now): ")[1].strip()
    s = _store(tmp_path)
    assert s.count_tokens() == 1 and s.get_token(hash_token(token))["name"] == "bootstrap"
    s.close()
    assert main(["server", "init"]) == 0                 # idempotent -> no second token
    s2 = _store(tmp_path)
    assert s2.count_tokens() == 1
    s2.close()


def test_init_uses_env_bootstrap_token(tmp_path, monkeypatch, capsys):
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", "my-root-token")
    assert main(["server", "init"]) == 0
    assert "admin bootstrap token" not in capsys.readouterr().err   # provided -> not printed
    s = _store(tmp_path)
    assert s.get_token(hash_token("my-root-token"))["name"] == "bootstrap"
    s.close()


def test_init_rotates_the_bootstrap_token_to_a_changed_env_value(tmp_path, monkeypatch, capsys):
    """The environment stays authoritative after the first init: a regenerated or rotated
    OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN becomes the bootstrap root (the old hash revoked,
    every other token untouched) rather than a value the server silently refuses."""
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", "first-root")
    assert main(["server", "init"]) == 0
    s = _store(tmp_path)
    s.add_token(hash_token("site-token"), "website", ["accounts.all", "accounts"])
    s.close()
    monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", "second-root")   # a fresh Blueprint
    capsys.readouterr()
    assert main(["server", "init"]) == 0
    assert "bootstrap token rotated from OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN" in capsys.readouterr().err
    s = _store(tmp_path)
    old, new = s.get_token(hash_token("first-root")), s.get_token(hash_token("second-root"))
    assert old["revoked"] and new["name"] == "bootstrap" and not new["revoked"]
    assert set(new["scopes"]) == {"publish", "manage", "observe", "accounts", "accounts.all",
                                  "register"}
    assert not s.get_token(hash_token("site-token"))["revoked"]     # nobody else's business
    assert s.count_tokens() == 3
    s.close()
    # idempotent: the same value again changes nothing
    assert main(["server", "init"]) == 0
    assert "bootstrap token" not in capsys.readouterr().err
    s = _store(tmp_path)
    assert s.count_tokens() == 3
    s.close()
    # the value names another live token (the site's own doubling as root): in step, nothing to do
    monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", "site-token")
    assert main(["server", "init"]) == 0
    assert "bootstrap token" not in capsys.readouterr().err
    s = _store(tmp_path)
    assert s.count_tokens() == 3 and not s.get_token(hash_token("second-root"))["revoked"]
    s.close()


def test_init_never_resurrects_a_revoked_root(tmp_path, monkeypatch, capsys):
    """An operator who revoked the bootstrap token, or the very token the environment
    names, meant it: init warns and leaves the revocation standing. And with no
    bootstrap row at all (a database that only ever had issued tokens), a set
    environment adds one."""
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", "first-root")
    assert main(["server", "init"]) == 0
    assert main(["server", "token", "revoke", hash_token("first-root")]) == 0
    capsys.readouterr()
    for value in ("first-root", "second-root"):        # the revoked one itself, or a new value
        monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", value)
        assert main(["server", "init"]) == 0
        assert "names a revoked token; leaving it revoked" in capsys.readouterr().err
        s = _store(tmp_path)
        assert s.count_tokens() == 1 and s.get_token(hash_token("second-root")) is None
        s.close()
    # unset: init has nothing to say about tokens at all
    monkeypatch.delenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN")
    assert main(["server", "init"]) == 0
    assert "token" not in capsys.readouterr().err
    # no bootstrap row, only an issued token: the environment's value is added as the root
    s = _store(tmp_path)
    s.execute("DELETE FROM admin_tokens")
    s.add_token(hash_token("ci"), "ci", ["publish"])
    s.close()
    monkeypatch.setenv("OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN", "third-root")
    assert main(["server", "init"]) == 0
    assert "bootstrap token added from OPENMV_OTA_ADMIN_BOOTSTRAP_TOKEN" in capsys.readouterr().err
    s = _store(tmp_path)
    assert s.get_token(hash_token("third-root"))["name"] == "bootstrap" and s.count_tokens() == 2
    s.close()


def test_account_delete_removes_everything_it_owned_but_its_history(tmp_path, monkeypatch, capsys):
    """The one hard delete: refused while the account is active and without --yes; then
    every row the account owned goes, its artifacts go from storage, its audit history
    stays with the deletion appended, and another account is untouched."""
    from openmv_ota.server.storage import LocalArtifactStorage
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    monkeypatch.setenv("OPENMV_OTA_STORAGE_BACKEND", "local")
    monkeypatch.setenv("OPENMV_OTA_STORAGE_LOCATION", str(tmp_path / "blobs"))
    assert main(["server", "account", "create", "--name", "DroneCo"]) == 0
    doomed = capsys.readouterr().out.strip().split()[0]
    assert main(["server", "account", "create", "--name", "Keeper"]) == 0
    keeper = capsys.readouterr().out.strip().split()[0]
    s = _store(tmp_path)
    blobs = LocalArtifactStorage(tmp_path / "blobs")
    for acct, rid in ((doomed, "rel_gone"), (keeper, "rel_kept")):
        reps = [{"format": "full", "url": "full.bin"}, {"format": "delta", "url": "from-1.0.0.patch"}]
        s.add_release(release_id=rid, product_id=7, product="cam", version="1.1.0",
                      payload_version=2, min_platform_version=1, image_sha256="ab" * 32,
                      image_size=3, representations=reps, manifest_key=f"manifests/{rid}/manifest.bin",
                      image_key=f"artifacts/{rid}/full.bin", account_id=acct,
                      sbom_key=f"sbom/{rid}/sbom.cdx.json")
        for key in (f"manifests/{rid}/manifest.bin", f"artifacts/{rid}/full.bin",
                    f"artifacts/{rid}/from-1.0.0.patch", f"sbom/{rid}/sbom.cdx.json"):
            blobs.put(key, b"xyz", "application/octet-stream")
        s.upsert_device(device_id=f"cam-{acct[-4:]}", product_id=7, account_id=acct)
        s.bind_device_account(f"cam-{acct[-4:]}", acct, source="test")
        s.declare_cohort("beta", account_id=acct)
        s.add_webhook(account_id=acct, url="https://hooks.test/" + acct, events=["*"], secret="s")
    s.execute("UPDATE releases SET representations = 'not json' WHERE release_id = 'rel_gone'")
    s.close()
    # active: refused; deactivated but no --yes: a dry run that changes nothing
    assert main(["server", "account", "delete", "--account-id", doomed, "--yes"]) == 1
    assert "is active" in capsys.readouterr().err
    assert main(["server", "account", "deactivate", "--account-id", doomed]) == 0
    capsys.readouterr()
    assert main(["server", "account", "delete", "--account-id", doomed]) == 1
    assert "would delete" in capsys.readouterr().out
    s = _store(tmp_path)
    assert s.get_account(doomed) is not None and s.count_tokens() == 2   # one per account
    s.close()
    # one artifact refuses to go: reported, the rest removed, the rows already gone
    real_delete = LocalArtifactStorage.delete
    def flaky(self, key):
        if key.endswith("manifest.bin"):
            raise OSError("bucket said no")
        real_delete(self, key)
    monkeypatch.setattr(LocalArtifactStorage, "delete", flaky)
    assert main(["server", "account", "delete", "--account-id", doomed, "--yes"]) == 0
    out, err = capsys.readouterr()
    assert "deleted %s" % doomed in out and "1 releases" in out and "1 devices" in out
    assert "2 of 3 artifact(s) removed" in out          # manifest, image, sbom (deltas were unreadable)
    assert "manifests/rel_gone/manifest.bin was not removed" in err
    s = _store(tmp_path)
    assert s.get_account(doomed) is None and s.get_account(keeper)["name"] == "Keeper"
    assert s.get_release("rel_gone") is None and s.get_release("rel_kept") is not None
    assert s.count_tokens() == 1                      # the keeper's
    assert not blobs.exists("artifacts/rel_gone/full.bin") and blobs.exists("artifacts/rel_kept/full.bin")
    assert blobs.exists("manifests/rel_gone/manifest.bin")   # the one the storage refused
    assert s.list_tokens(keeper) and not s.list_tokens(doomed)
    assert [w for w in s.list_webhooks(keeper)] and not s.list_webhooks(doomed)
    trail = s.read_audit(action="account.delete")
    assert len(trail) == 1 and trail[0]["entity_id"] == doomed
    assert trail[0]["data"]["rows"]["releases"] == 1
    s.close()
    assert main(["server", "account", "delete", "--account-id", doomed, "--yes"]) == 1
    assert "no such account" in capsys.readouterr().err


def test_the_store_itself_refuses_to_delete_a_missing_or_active_account(tmp_path, monkeypatch):
    """The guards live in the store too, not only in the callers: a ghost and an active
    account are refused whoever asks."""
    import pytest
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "account", "create", "--name", "Live"]) == 0
    s = _store(tmp_path)
    live = s.list_accounts()[0]["account_id"]
    with pytest.raises(ServerError, match="no such account"):
        s.delete_account("acct_ghost")
    with pytest.raises(ServerError, match="is active"):
        s.delete_account(live)
    assert s.get_account(live) is not None
    s.close()


def test_token_rotate_keeps_a_product_limit_and_refuses_a_revoked_token(tmp_path, monkeypatch, capsys):
    """The CLI's rotate had the two faults the API's had: the replacement of a limited token
    was for the whole account, and a revoked token came back live."""
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    s = _store(tmp_path)
    s.migrate()
    s.add_token(hash_token("lim"), "partner", ["observe"], account_id="a", products=[7])
    s.add_token(hash_token("dead"), "old", ["publish"], account_id="a")
    s.revoke_token(hash_token("dead"))
    s.close()
    assert main(["server", "token", "rotate", hash_token("lim")]) == 0
    new = capsys.readouterr().out.strip()
    s = _store(tmp_path)
    assert list(s.get_token(hash_token(new))["products"]) == [7]
    s.close()
    assert main(["server", "token", "rotate", hash_token("dead")]) == 1
    assert "revoked" in capsys.readouterr().err


def test_a_token_is_named_by_the_start_of_its_hash(tmp_path, monkeypatch, capsys):
    """`token list` prints the first 16 characters of each hash. Rotate takes that too, and
    a start two tokens share names neither."""
    from openmv_ota.server.auth import hash_token
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "migrate"]) == 0
    s = _store(tmp_path)
    s.add_token(hash_token("one"), "one", ["manage"])
    s.add_token(hash_token("two"), "two", ["manage"])
    s.execute("UPDATE admin_tokens SET token_hash = 'aaaaaaaa1111' WHERE name = 'one'")
    s.execute("UPDATE admin_tokens SET token_hash = 'aaaaaaaa2222' WHERE name = 'two'")
    s.close()
    capsys.readouterr()
    assert main(["server", "token", "revoke", "aaaaaaaa"]) == 1
    assert "2 tokens' hashes start with aaaaaaaa: give more of it" in capsys.readouterr().err
    assert main(["server", "token", "rotate", "aaaaaaaa"]) == 1
    assert main(["server", "token", "revoke", "aaaaaaa"]) == 1       # too little of it to name one
    assert main(["server", "token", "rotate", "aaaaaaaa1"]) == 0
    s = _store(tmp_path)
    assert s.get_token("aaaaaaaa1111")["revoked"] and not s.get_token("aaaaaaaa2222")["revoked"]
    s.close()


def test_the_scheduled_scan_covers_the_unnamed_account(tmp_path):
    """A self-hosted server works in the account with no name, which has no row to list."""
    s = _store(tmp_path)
    s.migrate()
    s.add_account("acct_b", "B")
    assert server_cli._scan_accounts(s) == ["", "acct_b"]
    s.close()


def test_every_token_and_account_command_writes_the_audit_row_the_api_would(tmp_path, monkeypatch,
                                                                             capsys):
    """What an operator did at the server's shell was in no account's history: each command
    now writes the row the admin API writes for the same act, under the account acted on."""
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "account", "create", "--name", "DroneCo"]) == 0
    account_id = capsys.readouterr().out.strip().split()[0]
    assert main(["server", "account", "rename", "--account-id", account_id, "--name", "New"]) == 0
    assert main(["server", "token", "issue", "--name", "ci", "--account-id", account_id]) == 0
    capsys.readouterr()
    s = _store(tmp_path)
    issued = [t for t in s.list_tokens() if t["name"] == "ci"][0]["token_hash"]
    s.close()
    assert main(["server", "token", "rotate", issued[:16]]) == 0
    s = _store(tmp_path)
    rotated = [t for t in s.list_tokens() if t["name"] == "ci" and not t["revoked"]][0]["token_hash"]
    s.close()
    assert main(["server", "token", "revoke", rotated[:16]]) == 0
    assert main(["server", "account", "deactivate", "--account-id", account_id]) == 0
    assert main(["server", "account", "activate", "--account-id", account_id]) == 0
    assert main(["server", "account", "deactivate", "--account-id", account_id]) == 0
    assert main(["server", "account", "delete", "--account-id", account_id, "--yes"]) == 0
    s = _store(tmp_path)
    rows = s.query_all("SELECT actor, action, entity_id, account_id, data FROM audit ORDER BY seq")
    s.close()
    mine = [(r["action"], r["entity_id"]) for r in rows if r["account_id"] == account_id]
    assert [a for a, _ in mine] == ["account.create", "token.issue", "account.rename",
                                    "token.issue", "token.rotate", "token.revoke",
                                    "account.deactivate", "account.activate",
                                    "account.deactivate", "account.delete"]
    assert ("token.revoke", rotated) in mine
    import json
    for r in rows:
        if r["account_id"] == account_id and r["action"] != "account.delete":
            assert r["actor"] == "server cli" and json.loads(r["data"])["via"] == "server cli", r


def test_the_audit_row_names_no_user_where_the_shell_has_none(tmp_path, monkeypatch, capsys):
    """A container's user may have no entry in the user database: the row says so."""
    import getpass
    import json

    def nobody():
        raise OSError("no such user")
    monkeypatch.setattr(getpass, "getuser", nobody)
    monkeypatch.setenv("OPENMV_OTA_DATABASE_URL", _db(tmp_path))
    assert main(["server", "account", "create", "--name", "Solo"]) == 0
    s = _store(tmp_path)
    (row,) = s.query_all("SELECT data FROM audit WHERE action = 'account.create'")
    s.close()
    assert json.loads(row["data"])["os_user"] == "?"

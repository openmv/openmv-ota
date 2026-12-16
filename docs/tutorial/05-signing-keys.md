# Signing keys

*[← 4 · OTA projects](04-ota-projects.md) · [Index](00-introduction.md) · [6 · Building →](06-building.md)*

---

A camera trusts exactly two **root** public keys baked into its firmware and its boot
stub — nothing can replace them without re-flashing. Every key that signs an image is
introduced to the camera by a **certificate** the root signed, carried in the image's
trailer. So `new --ota` mints the roots and a
signing-key set, certifies every key, and `openmv-ota project keys` manages the set for
the product's life. The root private keys sign certificates and nothing else; keep them
offline.

## The key set

The signing keys have two roles, on P-256 (ES256 — certified keys carry no other curve):

| Role | id range | Default count | Purpose |
|---|---|---|---|
| `factory` | `0x0001`+ | 8 (`--factory-keys`) | One per manufacturing run; *you* sign the factory image with it and ship the manufacturer the finished binary. A distinct id per run is for **attribution** (telling which run cut an image) and `revoke`, not key isolation. |
| `ota` | `0x0100`+ | 32 (`--ota-keys`) | The rotation pool; over-the-air updates are signed with one of these, rotated over the product's life. |

The two ranges are well-separated so the pools never collide at realistic counts.
The current signer is the first OTA key (`0x0100`), recorded as `signing_key_id`
in `openmv-ota.toml`'s `[ota]` section.
`build romfs` signs with that key and puts the key's certificate in the trailer, so
the device chains it to a root rather than looking it up by id.

`keys/trusted_keys.json` is the committed signing-key set. Each entry is a key id, its
COSE algorithm, its role, the public key as an uncompressed EC point in hex, and its
certificate (160 bytes, hex) — the `kind` inside the certificate follows the role:

```json
{
  "schema": 1,
  "keys": [
    {"key_id": 1,   "alg": -7, "role": "factory", "pubkey": "04…", "revoked": false, "cert": "4f4d5643…"},
    {"key_id": 256, "alg": -7, "role": "ota",     "pubkey": "04…", "revoked": false, "cert": "4f4d5643…"}
  ]
}
```

`keys/root_keys.json` is the committed root set, the one the firmware build bakes into
its `ROOT_KEYS` table: root `0` (the primary, which certifies the keys above) and root
`1` (a backup):

```json
{
  "schema": 1,
  "roots": [
    {"root_id": 0, "alg": -7, "pubkey": "04…"},
    {"root_id": 1, "alg": -7, "pubkey": "04…"}
  ]
}
```

## Provisioning (`new --ota`)

| Flag | Effect |
|---|---|
| `--sig-alg {ES256,ES384,ES512}` | Signature algorithm for the whole set (default `ES256`, and the only one that works: certificates carry P-256 keys, so the others are refused). |
| `--ota-keys N` | Rotation-pool size to provision (default 32). |
| `--factory-keys N` | Factory-key reserve, one per manufacturing site (default 8). |
| `--key-passphrase-file FILE` | Passphrase (read from FILE) that encrypts the private keys at rest. |
| `--dev` | Throwaway dev keys with a cached random passphrase — nothing to manage, and the production build rail refuses them. |
| `--keys-from PROJECT` | Provision nothing: copy another project's whole key set instead, so cameras can move between the two products. |

**Provision generously.** The rotation pool is the project's supply of OTA keys —
`--ota-keys` below 4 warns.

**Backed up at birth.** `new` always writes the one-file key backup
(`keys-backup.bin`, the same artifact as `project keys backup`) in the very step
that creates the keys, so there is never a moment where the only copy lives on
this machine — **move it off this machine** (a vault, an offline drive). A `--dev`
project skips it: its keys are disposable.

**Re-running `new --force` over an existing OTA project keeps its keys.** It rewrites
the project's files and leaves the roots, the signing keys and the payload keys as they
are. Replacing them is its own flag, `--force --new-keys`, because devices already in
the field trust the *old* keys and will reject updates signed by the new ones — you
would have to re-flash them. `new` warns when you ask for it; only do it for a fresh
fleet, and back up the old keys first.

### The passphrase

The private keys are **always encrypted at rest** — there is no plaintext mode. So
`new --ota` needs a passphrase to encrypt under, and accepts exactly two sources:
`--key-passphrase-file` (a real passphrase you manage) or `--dev` (a random
throwaway cached in `keys/.dev-passphrase`, so there is nothing to manage — and the
production build rail refuses images signed with dev keys). On a terminal, omitting
both gets you an **interactive prompt, typed twice and required to match** — a
mistyped new passphrase would seal your future key supply under a string nobody
knows. Provisioning reads **no environment variable**: an invisible source has no
place at this moment. (Passphrases travel in files or a prompt rather than on the
command line itself, where they would land in shell history and `ps` output.)

Every **signing build** needs the same passphrase back, and resolves it in
priority order: the project's cached dev passphrase when present, then
`--key-passphrase-file`, then the `OPENMV_OTA_KEY_PASSPHRASE` environment
variable (what CI uses), and finally an interactive prompt on a terminal — day
to day you simply type it; the file flag exists for scripts. Signing accepts
the environment where provisioning refuses it, deliberately: a wrong value at
signing fails loudly and signs nothing, while a wrong value at provisioning
would silently seal the key supply. A `--dev` project signs without any of
this; the production rail stays closed unless a build is passed
`--allow-dev-key` — `build romfs`, `build factory-romfs`, and on a boot-stub board
`build firmware` and `build stub`, whose stub footer the factory key signs.

## Day to day: `status` and `rotate`

```bash
openmv-ota project keys status   # current signer, pool usage, revoked count
openmv-ota project keys rotate   # advance to the next OTA key
```

- **`status`** reports the current signing key + algorithm, how far through the
  pool you are (`#3 of 32`), how many keys are used / remaining / revoked, the
  factory-key count, the certificate epoch releases are signed at, and how many private PEMs are on this machine (so you know if
  you're on the signing machine). Keys encrypted at fewer rounds than the tool writes now are
  counted on that line, with the command that rewrites them.

- **`rotate`** advances `[ota].signing_key_id` to the next key in the
  pre-provisioned pool — it doesn't mint a key. Old releases keep verifying (their
  key stays trusted); rotation just limits how much any one key signs. It errors
  when the pool is exhausted. Commit
  `openmv-ota.toml` — git is your rotation log.

## A bigger pool: `add`

```bash
openmv-ota project keys add --ota-keys 2
```

`add` mints more keys and has root 0 certify them, so it needs
`keys/private/root-0.pem` on this machine. A camera embeds the roots, not the
signing keys, so every camera in the field accepts the new keys as they are: no
firmware change, no release. The new ids follow the highest of their role, and the
signing key does not move.

```
$ openmv-ota project keys add --ota-keys 2
Added 0x0120, 0x0121 (encrypted PEMs in keys/private).
  Root 0 certified them at the project's epoch, so cameras accept them as they are.
  The signing key has not moved: `project keys rotate` reaches the new OTA keys.
  Commit keys/trusted_keys.json. Back the new private keys up: `project keys backup`.
```

| Flag | Effect |
|---|---|
| `--ota-keys N` | OTA keys to add (default 0). |
| `--factory-keys N` | Factory keys to add (default 0). Factory ids end at `0x00ff`. |
| `--backend {pkcs11,aws-kms,gcp-kms,azure-kms}` | Make the keys inside an external backend. Without it each key is an encrypted PEM in `keys/private`. |
| `--set KEY=VALUE` | A backend config field (repeatable); with `--backend`. |
| `--key-passphrase-file FILE` | File holding the project passphrase, which unlocks the root key. |

## Compromise: `revoke` and `retire`

```bash
openmv-ota project keys revoke 0x0100     # stop signing with a compromised key (reversible)
openmv-ota project keys unrevoke 0x0100
openmv-ota project keys retire            # make cameras refuse the revoked keys (permanent)
```

**`revoke`** is the rare exception, for a **compromised** private key (HSM
breach, leaked CI secret). For normal hygiene you just rotate; revoke is for "an
attacker has this key and could forge images." It sets `revoked` on the key in
`keys/trusted_keys.json` (kept, never deleted), so `build romfs` refuses to sign
with it and `rotate` skips it. On its own it changes nothing on a camera, whose
copy of the key's certificate is in every image the key ever signed. It's
reversible with `unrevoke` (for a fat-fingered id or false alarm). Revoking the
current signer doesn't move it — `build romfs` will refuse until you `rotate`.

```
$ openmv-ota project keys revoke 0x0100
Revoked key 0x0100 (ota).
  This project no longer signs with it. Cameras still accept it until
  `openmv-ota project keys retire` and the release after. Commit keys/trusted_keys.json.
  Undo with: openmv-ota project keys unrevoke 0x0100
```

**`retire`** is what reaches the fleet. Every certificate carries an **epoch**, and
a camera refuses any certificate below the highest epoch it has confirmed a release
at. `retire` has the root sign a new certificate, one epoch up, for every key that
is not revoked, and leaves the revoked keys' certificates where they were:

```
$ openmv-ota project keys retire
Retired 0x0100: releases are signed at epoch 1 from now on.
  A camera refuses the retired keys, and every image signed before this, once it
  confirms a release built after it: rebuild and publish one. Until then nothing
  on a camera changes. This cannot be undone. Commit keys/trusted_keys.json.
```

Three things follow from how the epoch works:

- **It takes a release.** A camera moves to the new epoch when it confirms an image
  signed after the `retire`. Build and publish one; a camera that has not taken it
  yet still accepts the revoked key.
- **It takes the older releases with it.** Every image signed before the `retire`
  carries a certificate at the old epoch, the good keys' included. A camera past the
  new epoch refuses them all: it cannot be given an older release again, and the
  slot holding its previous release stops being a fallback until the next update
  fills it.
- **It is permanent.** No command lowers an epoch, on the host or on a camera, and
  a retired key cannot be unrevoked.

`retire` needs the root key (`keys/private/root-0.pem`) and the project passphrase.

| Flag | Effect |
|---|---|
| `--key-passphrase-file FILE` | Passphrase (read from FILE) that opens the root key. |

## Custody: backups and external backends

Unless an external backend holds them, the private keys exist in exactly
one place — your signing machine — so custody has its own verbs:

```bash
openmv-ota project keys backup                        # -> keys-backup.bin
openmv-ota project keys restore keys-backup.bin
```

**`backup` / `restore`** — the off-machine copy, and the way back. `backup`
writes every private key file into one integrity-checked file, `keys-backup.bin` —
the same file `new` already wrote, since the key set never changes. `restore`
rebuilds `keys/private/` from it on a replacement machine. The files are
archived exactly as they sit on disk, already encrypted, so `backup` takes no
passphrase. `restore` does (`--key-passphrase-file FILE`, or it asks): it opens
every key with it and checks each against the public keys the project commits,
and writes none of them unless all pass. A key the project no longer records (an
issuer since replaced) is left out, and named. A `--dev` project is refused a
backup — its passphrase is cached beside the keys, so a copy would be plaintext
in effect.
A backup never replaces one of other keys: after `project new --force
--new-keys`, the backup of the old keys (the only way left to update the fleet
that trusts them) moves to `keys/private/keys-backup-<time>.bin`, and the
command says so.

It carries the **boot ROM keys** too, once the project has them (`project keys rom`):
what a camera whose boot chain is closed trusts for good, the N6's ROM table, the RT1062's
HAB keys and the AE3's Alif keys. `restore` checks each against the public half its
`keys/secure_boot/<board>.json` records.

That archive also carries the project's **payload keys** — the board keys that
encrypt what a camera downloads.
They are minted with the signing keys, encrypted at rest under the same passphrase,
and they fail the same way: lose the signing key and you cannot sign an update the
fleet will accept; lose the board key and you cannot encrypt one the fleet can read.

### Keys from before 2026-11: `rewrap`

```bash
openmv-ota project keys rewrap
```

A private key on disk is encrypted under the passphrase with PBKDF2-HMAC-SHA256 at 600 000
rounds, so a stolen copy costs a guesser 600 000 hashes a try. Keys minted before 2026-11 were
written at the library's 2048, which a GPU tries millions of times a second. `rewrap` writes each
of those again at 600 000: the same key under the same passphrase, so nothing a camera or the
server holds changes. It opens every key before it writes any, so a wrong passphrase rewrites
none. It writes `keys-backup.bin` again too, and the old one is replaced rather than kept,
because it holds the same keys at the old count. Replace the copies of it you moved off the
machine as well. A project with no such keys gets a one-line answer and no passphrase prompt.

| Option | Meaning |
|---|---|
| `--key-passphrase-file FILE` | Passphrase (read from FILE) the keys are under, and stay under. Without it, `OPENMV_OTA_KEY_PASSPHRASE`, then a prompt (a `--dev` project uses its cached one). |

### External backends (HSM / cloud KMS)

The keys don't have to live on disk at all. `keys/backends.json` (committed) maps a
trusted `key_id` to how *this project* reaches that key's private material; a key
with no record uses its local encrypted PEM, so external and local keys mix freely
in one set. The records hold only **non-secret** references — ARNs, token and
object labels, module paths. Secrets come from the environment, never the repo: a
PKCS#11 PIN from `OPENMV_OTA_PKCS11_PIN`, cloud credentials from whatever the
provider's SDK finds. A `pin` in a record is refused. So is anything that names code to
load (a PKCS#11 library, a custom signer's factory): the records come with the project,
and what a machine loads to sign is that machine's to say, in its environment. That is what lets teammates
and CI commit-and-sign without reconfiguring.

```bash
openmv-ota project keys backend show                  # each key's backend
openmv-ota project keys backend configure 0x0100 --backend aws-kms \
    --set uri=arn:aws:kms:us-east-1:111122223333:key/example
OPENMV_OTA_PKCS11_MODULE=/usr/lib/softhsm/libsofthsm2.so \
openmv-ota project keys backend provision --backend pkcs11 --set token_label=openmv
```

**`configure`** is bring-your-own-key: it points one **existing** trusted key at
external material you already hold. **`provision`** goes further — it mints a whole
fresh key set *inside* the backend (`C_GenerateKeyPair` on a token, the provider's
create-key API in a KMS) and rewrites `keys/trusted_keys.json` +
`keys/backends.json` from the returned public halves, so the private half **never
exists on this machine**. It defaults to `--ota-keys 4 --factory-keys 1` because
external keys are often billable. The new keys are certified by the project's root
one epoch above the keys they replace, so cameras accept what they sign as they are,
and `provision` retires the old set: a camera refuses every earlier key, and every
image one signed, once it confirms a release signed by a new one. Commit both files.

Each backend's record, and the pip extra that enables it — extras rather than
default dependencies because the cloud SDKs are heavy, conflict-prone, and each
one you install is supply-chain surface you own; nearly every project uses at
most one:

| `--backend` | Record fields (`--set k=v`) | Extra |
|---|---|---|
| `pkcs11` | `token_label`, `object_label` (defaults to `<role>-<keyid>`); the token's library (its `.so`) comes from `OPENMV_OTA_PKCS11_MODULE` and the PIN from `OPENMV_OTA_PKCS11_PIN`, never a record | `openmv-ota[hsm]` |
| `aws-kms` | `uri` — the key ARN | `openmv-ota[aws-kms]` |
| `gcp-kms` | `uri` — the crypto-key **version** resource name | `openmv-ota[gcp-kms]` |
| `azure-kms` | `uri` — the vault key URL (`provision` takes `vault_url`) | `openmv-ota[azure-kms]` |
| `custom` | whatever your signer reads; the `pkg.module:callable` that returns the `Signer` comes from `OPENMV_OTA_SIGNER_FACTORY`, never a record | — |

**How well each is proven.** `gcp-kms`, `aws-kms` and `azure-kms` have been run end to end
against the real services — `provision` minting a key set in the service, then `build romfs`
signing through it, with the result verified the way a device verifies it — and `pkcs11` against
SoftHSM. (`aws-kms` also works with `aws login` credentials; the extra pulls in the `crt` support
that needs. `azure-kms` uses whatever azure-identity finds, such as `az login`; the vault needs
RBAC authorization, with Key Vault Crypto Officer to provision and Crypto User to sign.)

At build time nothing changes on the surface: `build romfs` looks up the signing
key's record and signs through it — a token signs the digest on-token, a KMS signs
in the cloud (the raw `R||S` length is checked either way) — and `backup` /
`restore` simply don't apply to external keys, because there is nothing on disk to
lose.

### What a pooled KMS backend costs

`provision` defaults to `--ota-keys 4` (not the on-disk default of 32) because a cloud KMS
bills for keys that just sit there. An OTA pool is mostly **idle**: the keys are minted up
front and only sign at a build or a rotation, so signing operations are rare, and the cost
that matters is the **per-key monthly charge** — paid on every key in the pool whether or
not it has been rotated in yet.

| Backend | Per key / month | Sign | A 32-key pool, idle |
|---|---|---|---|
| AWS KMS (asymmetric) | $1.00 | $0.15 / 10k | ~$32 / month |
| GCP Cloud KMS, software | ~$0.06 | $0.03 / 10k | ~$2 / month |
| GCP Cloud KMS, HSM | $1.00–$2.50 | $0.03 / 10k | ~$32–$80 / month |
| Azure Key Vault, software keys | none | $0.03 / 10k | ~$0 |

Representative rates as of 2026 — confirm against each provider's current pricing:
[AWS](https://aws.amazon.com/kms/pricing/), [GCP](https://cloud.google.com/kms/pricing),
[Azure](https://azure.microsoft.com/pricing/details/key-vault/). (Azure's Managed HSM is a
different, flat-rate pooled model, not per-key.)

So on **AWS** or **GCP-HSM** a large idle pool is real recurring money: size it to the
rotations you expect over the product's service life and no more — but not too small either,
since the pool is what `rotate` draws from (4 is a floor, not a target), and
`keys add --backend` mints more when it runs low. On
**GCP-software** and **Azure software keys** the per-key cost is negligible, so the on-disk
default of 32 is essentially free. Signing volume is trivial everywhere — an OTA build signs
a handful of times a release, far under any free tier.

## The boot ROM's keys (`OPENMV_N6`, `OPENMV_RT1060`, `OPENMV_AE3`): `rom`

The keys above sign what the boot stub and the firmware check. Below them, the N6's boot ROM
checks the bootloader, against a table of eight P-256 keys of its own. Once a chip is locked
down, fuse words 160-167 hold the table's hash, and from then on the ROM runs only a bootloader
one of those keys signed. So the table is made once per project:

```
$ openmv-ota project keys rom create -b OPENMV_N6
$ openmv-ota project keys rom show -b OPENMV_N6
Boot ROM key table for OPENMV_N6 (stm32n6-ecdsa-p256), signing key 0
  key 0  f692936e42b0f8e00b55f85f8820311ae074654367cadd44891e044785e68409
  key 1  b8eb8a51a65c01c1c44673d15fda77bb1384cb241ecea06c1bc17db94a6df4f1
  key 2  5536df7ccdbd15a1da36dfd731e23e430e7ede5ae9f822fa949c81c86d5549b9
  key 3  37906301c106f9655db770207389a2b08a9909cbaac866b15f509703d74a79d4
  key 4  f47aa8beab9739280149fdb54f9250414f7b9f4e163ad3f2076ebbe6815703c1
  key 5  64107e66866870cbd31a638cafe1eab53552db86f9e9e7f640b5ee304e6c18e6
  key 6  08c4aeb405baff5900ad32153aebc0c285f423efe5df06ae3cfd2d71bf7434d2
  key 7  414045b898af7722965e161cbff566b02eabc608119174996490343546fe039b
  table hash  d542ca076ec65c2107fad8064b49d02895e6545df8c1d113cd360b655855ae06
  fuse words  160=0xd542ca07  161=0x6ec65c21  162=0x07fad806  163=0x4b49d028  164=0x95e6545d  165=0xf8c1d113  166=0xcd360b65  167=0x5855ae06
```

`keys/secure_boot/OPENMV_N6.json` is the public half (commit it). The private keys go to
`keys/private/rom-OPENMV_N6-0.pem` .. `-7.pem`, encrypted under the project passphrase like
every other private key, and into `keys backup` with them: a chip fused with the table runs
only a bootloader they sign, so losing them leaves a locked camera that can never take a new
bootloader. `create` refuses to make a second table. A table made elsewhere, as eight keys in
the layout ST's tools write (`privateKey00.pem` .. `privateKey07.pem`), is adopted with
`rom import -b OPENMV_N6 --from DIR --password-file FILE`: the keys are re-encrypted under the
project passphrase.

From then on `build firmware` signs the N6 bootloader with key 0 (STM32_SigningTool_CLI, from
the SDK) and checks the signed header carries the table. Only key 0 signs: once a chip holds
the table's hash, booting an image signed with key *k* revokes keys 0..*k*-1, so the other
seven are kept for a rotation. Until a chip is locked down the signature changes nothing: the
ROM checks it, and boots either way.

### The RT1062's: a HAB PKI

The RT1062's ROM checks the bootloader with HAB: RSA signatures by keys certified under one
of four super root keys (SRKs), whose table's hash goes into fuse words 0x18-0x1F. `rom
create -b OPENMV_RT1060` makes that PKI with NXP's `nxpcrypto` (from the SDK): a CA, four
SRKs, and under each a CSF key and an image key.

```
$ openmv-ota project keys rom create -b OPENMV_RT1060
$ openmv-ota project keys rom show -b OPENMV_RT1060
HAB keys for OPENMV_RT1060 (imxrt-hab4-rsa2048), signing SRK 0
  SRK 0  1763e24b7b360dc872c290e8b3f78a29b51988420383359d932148666734defe
  SRK 1  e24285bdb94455d04a418535898d2520029a100ecd2154f326a9d60039fa56c3
  SRK 2  4eadd85f69b62d48d44761d71f1abe8f80070241d264108e650aac7d47737356
  SRK 3  77d2dcb63f63f8e656904fbaf309231a3cab6e74586bc9db9cffabdcb7f5de4b
  SRK hash    ba2f499d54fb39edbbe8416eaab93e949d8388ca8d6949fcf6b1fec3628e4b5a
  fuse words  0x18=0x9d492fba  0x19=0xed39fb54  0x1a=0x6e41e8bb  0x1b=0x943eb9aa  0x1c=0xca88839d  0x1d=0xfc49698d  0x1e=0xc3feb1f6  0x1f=0x5a4b8e62
```

`keys/secure_boot/OPENMV_RT1060.json` holds the SRK table and every certificate (commit it);
the private keys go to `keys/private/hab-OPENMV_RT1060-*.pem` under the project passphrase,
and into the key backup. A PKI made elsewhere in `nxpcrypto`'s layout (`crts/`, `keys/`) is
adopted with `rom import -b OPENMV_RT1060 --from DIR`, adding `--password-file FILE` when its
keys are encrypted. From then on `build firmware` signs the RT bootloader with SRK 0
(`nxpimage`): the IVT names a CSF appended to the image. A PKI `nxpcrypto` makes has SRKs the
SRK table does not mark as CAs, so SRK 0's own key signs (HAB's fast authentication); a table
that marks them CAs has SRK 0's CSF and image keys sign instead. Until the chip's HAB is closed
the ROM checks the signature and boots either way; the bootloader keeps HAB's verdict where the
firmware can read it. The build also signs the same bootloader as the ROM's serial download
loads it into RAM (`build/OPENMV_RT1060-sdp-loader.bin`): a camera with HAB closed, recovered
over USB from its ROM, runs that one, which `flash` loads in place of NXP's unsigned flashloader.

### The AE3's: the Alif SE's key chain

The AE3's Secure Enclave (SE) boots what the TOC at the end of its MRAM lists, and checks a
signed entry through a chain of three RSA-3072 keys: a root key, whose 128-bit hash (HBK1) a
chip's provisioning burns into it; a secure boot key, which the root key certifies (Key1); and a
content key, which that key certifies (Key2) and which signs each image's hash. `rom create -b
OPENMV_AE3` makes the three keys and the two certificates.

```
$ openmv-ota project keys rom create -b OPENMV_AE3
$ openmv-ota project keys rom show -b OPENMV_AE3
Alif secure boot keys for OPENMV_AE3 (alif-cc312-rsa3072), signing with the content key
  rot      f8ddc28e46f9afba76a11b47dfe977ca29e30c151d770156b33d9ebadaeb023e
  sbkey    e9050771fc4ab90216d9ef911fdac130493def888f904ed0b89bb63989b197fa
  content  52f3a5ba464c9092c524d541119c9864ccbcc5747455374b96a1132e7189ecf5
  HBK1     f8ddc28e46f9afba76a11b47dfe977ca  (what provisioning burns)
```

`keys/secure_boot/OPENMV_AE3.json` holds the three public keys and both certificates (commit
it); the private keys go to `keys/private/alif-OPENMV_AE3-*.pem` under the project passphrase,
and into the key backup. Keys made with Alif's Security Toolkit are adopted from its layout
(`utils/key/`, `cert/`) with `rom import -b OPENMV_AE3 --from DIR`: the toolkit's own password
file opens them unless `--password-file FILE` names another, and the import checks the
certificates chain the keys and HBK1 is the root key's. From then on `build firmware` signs the
TOC: the firmware's TOC rule runs on a private copy of the toolkit holding the content key
alone, removed when the build ends, and the build refuses a TOC with an entry that does not carry
the project's Key1 and Key2 and a content certificate by the content key, or whose bootloader
entry names another bootloader. Until a chip is provisioned the SE checks a signed entry's chain and image hash,
and boots nothing when they fail, but takes any root key.

### Locking a chip: `flash lockdown`

`flash lockdown` takes an N6 from open to locked one irreversible step at a time, over the
camera's REPL:

| Step | What it does |
|---|---|
| `--step status` | Reads only: fuse words 18, 124 and 160-167, the ROM's verdict on the bootloader this boot, the key table in the bootloader's header, and whether debug is open. |
| `--step hash` | Burns the table hash into fuse words 160-167, locks them and reads them back. From then on the bootloader and the stub treat the camera as secure: they run only what the project's roots signed. |
| `--step close` | Burns the life cycle (word 18) and DFT_DISABLE (word 124): after the next power cycle the ROM runs only a bootloader the table signs. |

The two burning steps need `--confirm` with the camera's unique id, as `status` prints it.
Nothing on an open chip shows whether the burned hash is right: until a chip is closed, the
ROM's verdict covers only the bootloader's signature, not the fuses, and a chip closed on a
wrong hash runs no bootloader at all. So the fuse words are exactly what ST's own provisioning
burns: the table hash in big-endian words, as STM32CubeProgrammer's `-otp fwrite` writes the
hash file. An N6 closed with them boots its signed bootloader, and no other.
Locking the debug port is not a step: it is the last fuse a chip ever gets. Until then the debug
port of a closed N6 is open, and whoever holds the camera can read it with a probe.

`close` is the last command a camera takes over its REPL: from its next boot the firmware of a
closed chip opens no REPL and refuses the IDE protocol's script injection (the device lockdown),
so `--step status` reads a camera that is not yet closed. `flash` still reflashes it, asking for
the bootloader over the protocol.

On the RT1062 the same three steps burn HAB's fuses, and the hash is proven before anything
closes: HAB checks the bootloader on an open chip too, and the bootloader keeps its verdict.

| Step | What it does |
|---|---|
| `--step status` | Reads only: the SRK words (0x18-0x1F), word 6 (HAB closed, boot from fuses, the debug fuses), HAB's verdict this boot, and the SRK table in the bootloader's signature. |
| `--step hash` | Burns the SRK words still blank and reads them back, then resets the camera and wants HAB to have verified its bootloader against them, with no event. |
| `--step close` | Burns SEC_CONFIG[1] (word 6 bit 1), only after a boot HAB verified: from the next boot the ROM runs only a bootloader the SRK table signs. |

```
$ openmv-ota flash lockdown -b OPENMV_RT1060 --step status
camera 9d7b4061d7210e0c
  SRK hash (0x18-0x1F)   this project's SRK hash
  HAB (word 6 bit 1)     open
  boot from fuses        set
  HAB verdict this boot  success, no event
  bootloader SRK table   this project's
  SRK revoked            0x0
  debug                  open
```

After `close`, unplug the camera and plug it back in. A closed RT1062 puts its SNVS in the
secure state at every boot, and treats an active debug port as a security violation: once a
probe has touched the chip, even to read it, the next boot fails until a power cycle, and the
camera comes up in the ROM's serial downloader instead. Power it off and on and it boots.

On the AE3 `flash lockdown` provisions the Secure Enclave: it burns HBK1, the hash of the
project's Alif root key, with the project's two OEM keys (Kcp, Kce: sixteen random bytes each,
made with the keys and kept beside them, in the key backup) and moves the chip from its DM life
cycle to SE. The SE then boots only what the project's keys sign, and keeps the debug port shut
(it opens for one boot to a certificate the same keys sign). That is the last step a chip takes.
`--step status` shows where the chip stands: the SE firmware, the life cycle, HBK1, and whether
the boot table (the TOC) in MRAM is signed whole with the project's keys and names the
bootloader in MRAM. A provisioned SE takes no unsigned entry, so a camera whose table is not
signed whole is refused the next two steps. `--step rehearse` sends the SE the package in its
TEST_MODE: it checks it and burns nothing. `--step close --confirm <uid>` sends it for real.
Both go over the SE's UART: the running firmware hands the camera's USB port to it, and the
camera stays there until it is power-cycled. The SE-UART's speed follows the SE firmware the
camera reports (1.112 and later at 57600, before that the toolkit's 55000), and a package is
sent once: an answer that cannot be read after it went is reported as that, never resent. After
`close` the camera boots locked: its firmware opens no REPL, so `status` no longer reaches it,
and its bootloader's DFU reads back nothing.

```
$ openmv-ota flash lockdown -b OPENMV_AE3 --step close --confirm 0860680000000000
camera 0860680000000000
  SE firmware       SES B4 v1.112.0 Aug  5 2026 19:55:28
  life cycle        DM (1): not provisioned, debug open
  HBK1              blank
  boot table        signed with this project's keys (26864 bytes)
handing the camera's USB to its Secure Enclave's UART...
HBK1, Kcp and Kce burned: from the camera's next power-on its Secure Enclave is in SE, boots only what this project's keys sign, and keeps the debug port shut. ...
``` A project whose Alif keys came before the OEM
keys gets them made at its first rehearsal, and is told to back them up.

```
$ openmv-ota flash lockdown -b OPENMV_AE3 --step status
camera 0860aa4000000000
  SE firmware       SES B4 v1.112.0 Aug  5 2026 19:55:28
  life cycle        SE (5): provisioned, signatures enforced, debug closed
  HBK1              this project's root key
  boot table        signed with this project's keys (26752 bytes)
```

The H7 Plus and the Pure Thermal (STM32H743) have no boot ROM that checks a bootloader and no
fuse to keep a key in. Their lock is readout protection (RDP) level 1, an option byte: at level 1
neither the debug port nor the ROM's DFU reaches the flash. The bootloader an OTA build makes for
them checks the stub before it jumps, as the N6's does, keeps its own sector out of DFU's reach,
and on a locked chip gives out nothing over DFU; the stub then boots only a slot it verified, and
the firmware runs the device lockdown. Without that bootloader the lock would keep nothing (the
stock one writes and runs any stub over USB), so `close` wants it in flash first.

| Step | What it does |
|---|---|
| `--step status` | Reads only: the RDP level, whether an option change is pending, and whether the bootloader in flash is the project's `build/<board>-bootloader.bin` (the camera hashes as many bytes as the project's has). |
| `--step close` | Sets RDP level 1, only with the project's bootloader in flash. The camera runs on; from its next boot its firmware opens no REPL. |
| `--step open` | From the ROM's DFU (BOOT0 held at power-on, as for `flash bootloader`): takes RDP back to level 0, which erases the whole flash, then reads the flash's first bytes through the ROM's DFU, which only an open chip allows, and wants them erased. Needs `--confirm erase`. |

The M4 (STM32F427) locks the same way, with one difference: it has no stub, so nothing would
check what its bootloader wrote over DFU before running it. The bootloader an OTA build makes
for it takes no DFU at all on a locked chip, neither a download nor an upload. A locked M4
changes only through its running firmware (signed app updates over the network) until `open`.
Its level 1 protects from the camera's next reset.

Level 1 is the one lock here that comes back, and the way back takes everything with it: the
bootloader, the firmware and the camera's keys. After `open`, `flash bootloader` and `flash`
make it a camera again, with new keys, to be registered again. Level 1 keeps the debug port off
the flash, not off the RAM: a probe on a running camera reads what is in RAM at that moment.
Level 2 closes the debug port and the ROM's DFU for good; it is not a step here.

| Option | |
|---|---|
| `-b`, `--board` | `OPENMV_N6`, `OPENMV_RT1060`, `OPENMV_AE3`, `OPENMV4P`, `OPENMVPT` or `OPENMV2` |
| `--step` | `status`, `hash` or `close` (`status` alone on the AE3; `status`, `close` or `open` on the STM32H743 boards and the M4) |
| `--confirm UID` | the camera's unique id: what a burning step, or readout protection's `close`, needs (`erase` for `open`) |
| `--serial SN` | the camera's USB serial number, when several are attached |
| `--mpremote PATH` | mpremote to use (default: `python -m mpremote`) |
| `--dfu-util PATH`, `--sdk-home DIR` | the dfu-util `--step open` runs (default: the SDK's, else PATH) |

## See also

- [Integrating as a platform](25-platform-integration.md) — one key set for a fleet that moves between products.
- [The trailer](../reference/trailer.md#certificate) — the certificate and its epoch, field by field.
- [4 · OTA projects](04-ota-projects.md#files-an-ota-project-adds) — the `[ota]` section that records `signing_key_id`, and the other files an OTA project adds.
- [8 · Release artifacts](08-release-artifacts.md#encryption) — how the payload keys encrypt what a camera downloads.

---

*[← 4 · OTA projects](04-ota-projects.md) · [Index](00-introduction.md) · [6 · Building →](06-building.md)*

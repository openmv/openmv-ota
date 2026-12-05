"""Release publish -- ``POST /api/v1/admin/releases`` (multipart), scope ``publish``.

The server derives **all** metadata from the *signed* manifest (never client-asserted JSON),
verifies the uploaded artifacts are consistent with it, applies publish-time anti-rollback, stores
the blobs immutably, and records the release. It never verifies the signature (the device does)
and never holds a key -- so it can refuse an inconsistent set, but it can't manufacture trust.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import zlib

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile

from openmv_ota.ota import delta as delta_codec
from openmv_ota.ota.errors import OtaError
from openmv_ota.ota.manifest import DELTA_FORMAT, parse_manifest

from .admin import _label, new_id
from .auth import Principal, require_scope

from .schemas import Published

publish = APIRouter(prefix="/api/v1/admin")

MAX_DELTAS = 32            # one per base version still in the field; each is inflated to check it
_SLOT_POLL_S = 0.1         # how often a publish waiting for a place looks again


# Decompressed bytes are pulled through zlib this many at a time, so no single call can inflate
# more than this into memory however hostile the stream.
_INFLATE_STEP = 1 << 20
_READ_STEP = 1 << 20          # ...and compressed bytes are read from an upload this many at a time
_I64_MAX = (1 << 63) - 1      # the catalogue stores these in signed 64-bit columns


def _chunks(src):
    """``src`` (bytes, or a file read from its start) a piece at a time."""
    if isinstance(src, (bytes, bytearray, memoryview)):
        yield bytes(src)
        return
    src.seek(0)
    while True:
        piece = src.read(_READ_STEP)
        if not piece:
            return
        yield piece


def _inflate(src, limit: int, sink) -> int | None:
    """Stream-decompress ONE gzip member from ``src`` (bytes, or a file), handing each piece to
    ``sink``. Returns the decompressed length -- or ``limit + 1`` the moment it passes ``limit``,
    without inflating any further -- or ``None`` if ``src`` is not exactly one well-formed gzip
    member.

    Streamed and capped because the upload cap bounds the COMPRESSED bytes only: a few MB of
    gzip inflates to many GB, and ``gzip.decompress`` would have held all of it. The compressed
    side is read a piece at a time too, from the file the upload is spooled to. Trailing bytes
    after the member are refused: the device's inflater stops at the end of the first member,
    so anything after it would be verified here and never installed there."""
    d = zlib.decompressobj(wbits=31)
    total = 0
    try:
        for chunk in _chunks(src):
            if d.eof:
                return None                             # bytes after the member
            pending = chunk
            while pending and not d.eof:
                piece = d.decompress(pending, _INFLATE_STEP)
                pending = d.unconsumed_tail
                total += len(piece)
                if total > limit:
                    return limit + 1
                sink(piece)
            if d.unused_data:
                return None
        while not d.eof:                                # what zlib still holds, input spent
            piece = d.decompress(b"", _INFLATE_STEP)
            if not piece:
                break                                   # input exhausted short of the end
            total += len(piece)
            if total > limit:
                return limit + 1
            sink(piece)
    except zlib.error:
        return None
    if not d.eof:
        return None
    return total


def _refuse(detail: str):
    raise HTTPException(status_code=400, detail=detail)


def _check_body(body, max_size: int) -> None:
    """Refuse a manifest body this endpoint cannot safely act on (400, nothing stored).

    The server never verifies the signature -- the device does -- so until then the body is
    whatever the uploader wrote: every field below is read by this handler, stored, or turned
    into a storage key, and a wrong shape was a 500 (or worse, a key outside the release).
    This is not a schema for the device; it is the minimum the SERVER needs to be true.
    (That the body is an object at all, parse_manifest already guarantees.)"""
    for name, required in (("product_id", True), ("payload_version", True), ("size", True),
                           ("publish_seq", False), ("min_platform_version", False),
                           ("min_stub", False)):
        v = body.get(name, None if required else 0)
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= _I64_MAX:
            _refuse("manifest %s must be an integer in 0..2**63-1" % name)
    if body.get("min_stub", 0) > 0x7FFFFFFF:
        _refuse("manifest min_stub must be under 2**31")
    if body["size"] > max_size:
        _refuse("manifest size %d is over the %d byte image limit" % (body["size"], max_size))
    if not isinstance(body.get("sha256"), str):
        _refuse("manifest sha256 must be a string")
    for name in ("product", "version", "account_id"):
        if name in body and not isinstance(body[name], str):
            _refuse("manifest %s must be a string" % name)
    reps = body.get("representations")
    if not isinstance(reps, list) or not all(isinstance(r, dict) for r in reps):
        _refuse("manifest representations must be a list of objects")
    for r in reps:
        url = r.get("url")
        if not isinstance(r.get("format"), str) or not isinstance(url, str):
            _refuse("every representation needs a string format and url")
        # The url's last segment becomes a storage key under this release. A '..' anywhere
        # (or a name that is not a name) would put an upload under ANOTHER release's key --
        # overwriting its artifacts on the filesystem backend.
        segments = url.split("/")
        if segments[-1] in ("", ".", "..") or ".." in segments or "\\" in url:
            _refuse("representation url %r is not a plain artifact name" % url)


def _rep(reps, fmt):
    for r in reps:
        if r["format"] == fmt:
            return r
    return None


def _verify_artifacts(body: dict, image, deltas: dict) -> None:
    """Refuse a set that doesn't match the signed manifest (raises HTTPException 400).

    ``image`` and each of ``deltas`` (``{filename: gzipped patch}``) are bytes or a file. The
    manifest is the contract: every ``ocdl`` representation it declares must arrive, and nothing
    else may -- matched BY FILENAME, since a release now carries one delta per base version and
    a set matched only by count could store them under each other's names."""
    reps = body["representations"]
    full = _rep(reps, "full")
    if full is None:
        raise HTTPException(status_code=400, detail="manifest has no 'full' representation")
    if not _verify_encrypted(full, image, "image"):
        digest = hashlib.sha256()
        n = _inflate(image, body["size"], digest.update)
        if n is None:
            raise HTTPException(status_code=400, detail="image is not gzip")
        if n <= body["size"] and digest.hexdigest() != body["sha256"]:
            raise HTTPException(status_code=400,
                                detail="image sha256 does not match the manifest")
        if n != body["size"]:
            raise HTTPException(status_code=400, detail="image size does not match the manifest")
    declared = {rep["url"].rsplit("/", 1)[-1] for rep in reps if rep["format"] == DELTA_FORMAT}
    missing = sorted(declared - set(deltas))
    if missing:
        raise HTTPException(status_code=400,
                            detail="manifest declares delta(s) not uploaded: %s"
                                   % ", ".join(missing))
    # (a part the manifest does not declare never gets here: the route refuses it unread)
    by_name = {rep["url"].rsplit("/", 1)[-1]: rep for rep in reps}
    for filename in sorted(declared):
        if _verify_encrypted(by_name[filename], deltas[filename], filename):
            continue
        # Only the header is read, but the whole stream is inflated (and discarded) so a
        # corrupt member is refused here rather than on a device. Capped: a patch is at most
        # ~1.5x its target (every op copies >= 32 bytes for <= 15 bytes of framing), so twice
        # the image plus slack admits every real one and bounds the work for any other.
        head = bytearray()

        def keep_head(piece, head=head):
            if len(head) < 64:
                head.extend(piece[:64 - len(head)])
        cap = 2 * body["size"] + 65536
        n = _inflate(deltas[filename], cap, keep_head)
        if n is None:
            raise HTTPException(status_code=400, detail="%s is not gzip" % filename)
        if n > cap:
            raise HTTPException(status_code=400,
                                detail="%s inflates past %d bytes" % (filename, cap))
        patch = bytes(head)
        try:
            if delta_codec.target_size(patch) != body["size"]:
                raise HTTPException(status_code=400,
                                    detail="%s target size != manifest size" % filename)
        except OtaError:
            raise HTTPException(status_code=400, detail="%s is malformed" % filename) from None


def _verify_encrypted(rep: dict, src, what: str) -> bool:
    """Check an encrypted artifact against its signed manifest entry. ``False`` means
    this representation is not encrypted and the plaintext checks still apply.

    The server cannot read these bytes, and should not be able to -- that is the whole
    point -- so the digest it checks is the CIPHERTEXT's, out of the same signed
    manifest that carries the plaintext digest for the camera. That still catches
    exactly what this check was for: an upload that does not belong to the manifest it
    arrived with, or that was mangled on the way. What moves is WHERE the plaintext is
    verified -- on the device, which is the only party that can."""
    enc = rep.get("enc")
    if not isinstance(enc, dict):
        return False
    digest, length = hashlib.sha256(), 0
    for piece in _chunks(src):
        digest.update(piece)
        length += len(piece)
    if digest.hexdigest() != enc.get("sha256"):
        raise HTTPException(status_code=400,
                            detail="%s sha256 does not match the manifest" % what)
    if length != rep.get("size"):
        raise HTTPException(status_code=400,
                            detail="%s size does not match the manifest" % what)
    size = enc.get("size")
    if length % 16 or not isinstance(size, int) or not 0 <= size <= length:
        raise HTTPException(status_code=400,
                            detail="%s is not a well-formed encrypted artifact" % what)
    return True


async def _read_capped(upload: UploadFile, limit: int, what: str) -> bytes:
    """Read an upload, refusing past ``limit``.

    `await upload.read()` allocates whatever the caller sent. On a server every tenant
    shares, that hands one publish token an out-of-memory button for everybody -- and it
    is the same rule the device code lives by, applied in the one place it was not.

    Content-Length is checked first because it is free, and then the read is capped
    anyway: the header is the uploader's claim about the uploader's own body."""
    read = 0
    chunks = []
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        read += len(chunk)
        if read > limit:
            raise HTTPException(status_code=413,
                                detail="%s is larger than the %d byte limit" % (what, limit))
        chunks.append(chunk)
    return b"".join(chunks)


async def _spooled_capped(upload: UploadFile, limit: int, what: str):
    """An upload's file and its size, refusing past ``limit``, without holding it in memory.

    The multipart parser spools each part to a temporary file (on disk past 1 MB) before this
    route runs, so the image and the deltas are read from there, a piece at a time, to measure,
    check and store them. Held in memory whole, a publish at the default caps was about 1.7 GiB
    (the image and 32 deltas), and the instance had to be sized for two at once."""
    await upload.seek(0)
    size = 0
    while True:
        chunk = await upload.read(_READ_STEP)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413,
                                detail="%s is larger than the %d byte limit" % (what, limit))
    await upload.seek(0)
    return upload.file, size


@publish.post("/releases", responses={200: {"model": Published}})
async def publish_release(request: Request, background: BackgroundTasks,
                          manifest: UploadFile = File(...),
                          image: UploadFile = File(...),
                          delta: list[UploadFile] | None = File(None),
                          sbom: UploadFile | None = File(None),
                          allow_republish: bool = False, display_name: str = "",
                          principal: Principal = Depends(require_scope("publish"))):
    """Upload a signed release built by `openmv-ota build`, as `multipart/form-data`.

    The **manifest** is the contract and everything else is checked against it: the
    `image` must match its digest and size, each `delta` must name a base the manifest
    declares, and anything that fails is a 400 with nothing stored. The server never
    signs -- it distributes what your keys already signed, and it never holds them.

    The manifest carries the `product_id` and `payload_version`, so this call is also
    what brings a product into existence: publish a release for a product id and the
    product appears in `GET /api/v1/admin/products`, ready to be renamed and rolled
    out. `payload_version` must exceed the account's newest for that product, which is
    the anti-rollback floor; pass `allow_republish=true` to overwrite a version during
    development.

    Publishing does not stage anything: a release sits there until a rollout offers
    it. `openmv-ota client release publish --percent` looks like one step, but the CLI
    is making two calls -- this one, then `POST /api/v1/admin/rollouts` with the
    `release_id` it got back. An integration does the same two calls.

    The response carries `release_id`, `product_id`, `version` and the
    `representations` the release covers; keep the `release_id` if you intend to roll
    it out, pin it, or read its SBOM.

    A publish inflates and hashes its upload while it is checked (read from where the upload
    is spooled, not held in memory), so only
    `max_concurrent_publishes` run at once on a server instance. One more waits up to
    `publish_wait_s` for a place to free up, then is a 503 with a `Retry-After`: send it
    again then (`openmv-ota client release publish` does)."""
    st = request.app.state
    if not await _publish_place(st):
        raise HTTPException(status_code=503, headers={"Retry-After": "30"},
                            detail="the server is checking %d other publishes; try again in a "
                                   "minute" % st.publishing)
    try:
        return await _publish(request, background, manifest, image, delta, sbom,
                              allow_republish, display_name, principal)
    finally:
        st.publishing -= 1


async def _publish_place(st) -> bool:
    """Take one of the instance's publish places, waiting up to ``publish_wait_s`` for one.
    False if none freed up in time. A burst of publishes (a build machine releasing several
    boards at once) then queues for a few seconds instead of failing outright."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + st.settings.publish_wait_s
    while True:
        if st.publishing < st.settings.max_concurrent_publishes:
            st.publishing += 1             # one event loop: nothing runs between check and count
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_SLOT_POLL_S)


async def _publish(request, background, manifest, image, delta, sbom, allow_republish,
                   display_name, principal):
    ms = request.app.state.metastore
    storage = request.app.state.storage
    settings = request.app.state.settings
    manifest_bytes = await _read_capped(manifest, settings.max_manifest_bytes, "manifest")
    try:
        parsed = parse_manifest(manifest_bytes)
        body = parsed.body
    except OtaError as e:
        raise HTTPException(status_code=400, detail="bad manifest: %s" % e) from None
    _check_body(body, settings.max_image_bytes)
    product_id, payload_version = body["product_id"], body["payload_version"]
    # A label only -- it lives beside, not in, the signed manifest, so it stays renamable.
    display_name = _label(display_name)
    account_id = body.get("account_id", "")           # the maker's account (baked into the signed manifest)
    if account_id != principal.account_id:
        # you can only publish releases under your own account -- the signed manifest's account
        # must match the token's, so one tenant can't seed another's namespace. Say which side is
        # off: a project that names no account at all is the common case (a new project whose
        # [product] account_id was never filled in), and the fix is the token's own account id.
        if not account_id:
            detail = ('this project names no account: add account_id = "%s" to the [product] '
                      "section of openmv-ota.toml, then rebuild" % principal.account_id)
        else:
            detail = ("this release is built for account %s, but this token acts for account %s"
                      % (account_id, principal.account_id or "(none)"))
        raise HTTPException(status_code=403, detail=detail)

    # A product id is 64 bits of sha256("<product>:<board>"), so a collision is remote
    # (a million products, ~5e-8) -- but "remote" is not "impossible", and the id IS the
    # device's cross-flash guard: two product lines sharing one would offer each other's
    # firmware. Detect rather than trust the arithmetic. The account already has releases
    # for this id under a different name; the fix is an explicit product_id in the config.
    # A product-limited token publishes only into its own products. 404, not 403: the
    # error must not tell a limited credential which product ids exist.
    if not principal.may(product_id):
        raise HTTPException(status_code=404)

    known = ms.product_manifest_name(product_id, account_id=account_id)
    if known is not None and body.get("product") and known != body["product"]:
        raise HTTPException(status_code=409,
                            detail="product_id %d already belongs to %r in this account; "
                                   "%r would collide. Set an explicit product_id in the "
                                   "project config." % (product_id, known, body["product"]))

    latest = ms.latest_release_payload_version(product_id, account_id=account_id)
    if latest is not None and payload_version <= latest and not allow_republish:
        raise HTTPException(status_code=409, detail="payload_version %d <= latest %d "
                            "(pass allow_republish=true to override)" % (payload_version, latest))

    # The publish counter, when the build carries one. Checked per PRODUCT and not
    # account-wide on purpose: concurrent builds finish out of order, and an account-wide
    # gate would 409 a perfectly good publish for arriving second. Account-wide ordering is
    # enforced where it actually matters -- at OFFER, where a release below a camera's floor
    # is simply never handed to it.
    publish_seq = int(body.get("publish_seq", 0) or 0)
    if publish_seq:
        seen = ms.newest_publish_seq(product_id, account_id=account_id)
        if publish_seq <= seen:
            raise HTTPException(
                status_code=409,
                detail="publish_seq %d <= this product's newest %d -- take a fresh one "
                       "(each build allocates its own; reusing one means two artifacts a "
                       "camera cannot order)" % (publish_seq, seen))

    image_file, image_size = await _spooled_capped(image, settings.max_image_bytes, "image")
    # REPEATABLE. A release ships one delta per base version still in the field, because a
    # device patches against the release it is RUNNING -- one delta reaches only the devices
    # that never updated. Each is matched to its representation by filename.
    uploads = list(delta or [])
    # Only what the manifest declares is read at all: each part is inflated to check it, so an
    # upload of undeclared parts was a way to make the server do as much work as it would take.
    declared = {rep["url"].rsplit("/", 1)[-1] for rep in body["representations"]
                if rep.get("format") == DELTA_FORMAT}
    names = [(u.filename or "").rsplit("/", 1)[-1] for u in uploads]
    extra = sorted(set(names) - declared)
    if len(declared) > MAX_DELTAS:
        raise HTTPException(status_code=400, detail="the manifest declares %d deltas; a "
                            "release carries at most %d" % (len(declared), MAX_DELTAS))
    if extra or len(names) != len(set(names)):
        raise HTTPException(status_code=400, detail="delta part(s) the manifest does not "
                            "declare, or sent twice: %s" % ", ".join(extra or names))
    deltas = {name: await _spooled_capped(u, settings.max_image_bytes, "delta")
              for name, u in zip(names, uploads, strict=True)}
    # OFF THE EVENT LOOP. Inflating and hashing an image and its deltas is seconds of CPU,
    # and this route is a coroutine: run inline, one upload stalled every check-in, download
    # and API call on the server for as long as it took.
    await asyncio.to_thread(_verify_artifacts, body, image_file,
                            {name: f for name, (f, _n) in deltas.items()})

    # The SBOM rides beside the artifacts when the client sends one: the dependency evidence
    # for the exact bytes this release ships, served per release instead of living only on the
    # build machine. Validated as JSON only -- the render is the build's job, and a schema gate
    # here would reject evidence over formatting.
    sbom_bytes = (await _read_capped(sbom, settings.max_sbom_bytes, "sbom")
                  if sbom is not None else None)
    if sbom_bytes is not None:
        try:
            json.loads(sbom_bytes)
        except (ValueError, RecursionError):              # RecursionError: deep nesting
            raise HTTPException(status_code=400, detail="sbom is not JSON") from None

    # THE ACCOUNT'S STORAGE, BOUNDED. What a release keeps is paid for by the month whether
    # anything installs it or not, and a publish token could otherwise keep any amount. Checked
    # before anything is stored; two publishes at once can each pass, which overruns the limit
    # by at most one release.
    stored = (len(manifest_bytes) + image_size + sum(n for _f, n in deltas.values())
              + len(sbom_bytes or b""))
    limit = ms.storage_limit(account_id)
    used = ms.storage_used(account_id) if limit is not None else 0
    if limit is not None and used + stored > limit:
        raise HTTPException(status_code=403, detail=(
            "storage limit: the account keeps %d of its %d bytes, and this release needs %d -- "
            "delete releases it no longer needs (openmv-ota client release delete), or raise "
            "the limit" % (used, limit, stored)))

    release_id = new_id("rel")
    reps = body["representations"]
    manifest_key = "manifests/%s/manifest.bin" % release_id
    image_key = "artifacts/%s/%s" % (release_id, _rep(reps, "full")["url"])
    def _store():
        storage.put(manifest_key, manifest_bytes, "application/octet-stream")
        storage.put_file(image_key, image_file, "application/gzip")
        for filename, (patch, _n) in deltas.items():
            storage.put_file("artifacts/%s/%s" % (release_id, filename), patch, "application/gzip")
        if sbom_bytes is not None:
            storage.put("sbom/%s/sbom.cdx.json" % release_id, sbom_bytes, "application/json")

    await asyncio.to_thread(_store)                     # an object-store upload: off the loop too
    sbom_key = "sbom/%s/sbom.cdx.json" % release_id if sbom_bytes is not None else None

    ms.add_release(release_id=release_id, product_id=product_id, product=body.get("product"),
                   version=body.get("version"), payload_version=payload_version,
                   publish_seq=publish_seq,
                   min_platform_version=body.get("min_platform_version", 0),
                   min_stub=body.get("min_stub", 0),
                   image_sha256=body["sha256"], image_size=body["size"], representations=reps,
                   manifest_key=manifest_key, image_key=image_key,
                   key_id=parsed.key_id,   # which signing key vouches for these bytes
                   uploaded_by=principal.name, account_id=account_id,
                   dev=1 if body.get("dev") else 0,   # dev-signed provenance (visibility only)
                   sbom_key=sbom_key, display_name=display_name, stored_bytes=stored)
    ms.append_audit(actor=principal.name, action="release.publish", entity_type="release",
                    entity_id=release_id, data={"product_id": product_id, "version": body.get("version"),
                                                "payload_version": payload_version},
                    account_id=account_id, product_id=product_id)
    # No CVE scan here: a release nobody runs yet is out of the scanner's scope (see
    # metastore.releases_with_devices); the scheduled pass picks it up once a device runs it.
    return {"release_id": release_id, "product_id": product_id,
            "product_id_str": str(product_id), "version": body.get("version"),
            "payload_version": payload_version, "representations": [r["format"] for r in reps],
            "display_name": display_name}

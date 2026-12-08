/*
 * OpenMV boot stub -- the bootloader's check of the stub.
 *
 * Not part of the stub. `build firmware` compiles this file, with the same roots the stub
 * bakes in, into one object the OpenMV bootloader links: the OTA build's board overlay adds
 * it to the bootloader's link and turns the bootloader's jump into a call to
 * omv_ota_boot_check(). The boot ROM checks the bootloader, the bootloader checks the stub,
 * the stub checks every slot: on a chip that holds a secure boot key, no stage runs code the
 * previous one did not verify.
 *
 * On such a chip the bootloader jumps to the stub only if the stub's footer
 * (openmv_ota.ota.stub_footer) verifies: a factory certificate from one of the project's
 * roots, the certified key's signature over the footer, the code hashing to what the footer
 * names, this project's product and a stub at least BOOT_MIN_STUB (the stub the bootloader
 * was built with, so an older signed stub cannot come back). Otherwise the bootloader asks
 * itself for DFU and resets: it then waits in DFU, without its timeout, until a download
 * ends with a reset. DFU stays open on a closed chip; what it takes, nothing runs.
 *
 * A chip without a secure boot key jumps as it always has: the check costs nothing there.
 */
#include "stub.h"
#include "port.h"
#include "sha256.h"
#include "p256-m.h"

#define FOOTER_SIZE         (512)
#define FOOTER_MAGIC        (0x53564D4FU)   // "OMVS"
#define FOOTER_VERSION      (1)
#define FOOTER_HEADER       (32)
#define FOOTER_SIGNED       (FOOTER_HEADER + 32 + sizeof(certificate_t))   // 224
#define FOOTER_CRC          (FOOTER_SIGNED + 64)                            // 288

typedef struct __attribute__((packed)) {
    uint32_t magic;
    uint32_t version;
    uint32_t image_size;
    uint32_t stub_version;
    uint64_t product_id;
    uint64_t reserved;
} footer_header_t;

_Static_assert(sizeof(footer_header_t) == FOOTER_HEADER, "footer header");
_Static_assert(FOOTER_SIGNED == 224, "footer signed region");

static uint32_t boot_crc32(const uint8_t *data, size_t len) {
    uint32_t crc = 0xFFFFFFFFU;
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc >> 1) ^ (0xEDB88320U & (0U - (crc & 1U)));
        }
    }
    return ~crc;
}

static void boot_sha256(const uint8_t *data, size_t len, uint8_t out[32]) {
    CRYAL_SHA256_CTX ctx;
    sha256_init(&ctx);
    sha256_update(&ctx, data, len);
    sha256_final(&ctx, out);
}

static bool boot_ecdsa_ok(const uint8_t sig[64], const uint8_t pub[64], const uint8_t *msg, size_t len) {
    uint8_t hash[32];
    boot_sha256(msg, len, hash);
    return p256_ecdsa_verify(sig, pub, hash, sizeof(hash)) == P256_SUCCESS;
}

// p256-m asks for randomness only to make keys and signatures, which nothing here does.
int p256_generate_random(uint8_t *output, unsigned output_size) {
    (void) output;
    (void) output_size;
    return P256_RANDOM_FAILED;
}

// The stub's sector as flashed (code, 0xFF pad, footer in its last 512 bytes): does the
// bootloader run it? On false, *why names the check it failed (`why` may be NULL).
bool omv_ota_stub_ok(const uint8_t *sector, uint32_t sector_size, uint32_t min_stub, const char **why) {
    const char *dummy;
    why = why ? why : &dummy;
    if (sector_size < FOOTER_SIZE) {
        return *why = "sector", false;
    }
    const uint8_t *f = sector + sector_size - FOOTER_SIZE;
    footer_header_t h;
    certificate_t cert;
    memcpy(&h, f, sizeof(h));
    memcpy(&cert, f + FOOTER_HEADER + 32, sizeof(cert));
    uint32_t crc;
    memcpy(&crc, f + FOOTER_CRC, sizeof(crc));

    if (h.magic != FOOTER_MAGIC || h.version != FOOTER_VERSION || h.reserved != 0) {
        return *why = "footer", false;
    }
    if (boot_crc32(f, FOOTER_CRC) != crc) {
        return *why = "crc", false;
    }
    // Only the factory key signs a stub: it is flashed over USB with the factory image, and
    // an OTA key (or an issuer or desk key) has no business sealing one.
    if (cert.magic != CERT_MAGIC || cert.version != CERT_VERSION || cert.kind != CERT_KIND_FACTORY) {
        return *why = "cert", false;
    }
    if (cert.root_id >= STUB_ROOT_KEY_COUNT) {
        return *why = "root", false;
    }
    if (cert.alg != CERT_ALG_ES256 || cert.pubkey[0] != 0x04) {
        return *why = "cert-alg", false;
    }
    if (!boot_ecdsa_ok(cert.sig, STUB_ROOT_KEYS[cert.root_id], (const uint8_t *) &cert, CERT_SIGNED_SIZE)) {
        return *why = "cert-sig", false;
    }
    if (!boot_ecdsa_ok(f + FOOTER_SIGNED, cert.pubkey + 1, f, FOOTER_SIGNED)) {
        return *why = "sig", false;
    }
    if (STUB_PRODUCT_ID != 0 && h.product_id != STUB_PRODUCT_ID) {
        return *why = "product", false;
    }
    if (h.stub_version < min_stub) {
        return *why = "stub-version", false;
    }
    if (h.image_size == 0 || h.image_size > sector_size - FOOTER_SIZE) {
        return *why = "size", false;
    }
    uint8_t digest[32];
    boot_sha256(sector, h.image_size, digest);
    if (memcmp(digest, f + FOOTER_HEADER, sizeof(digest)) != 0) {
        return *why = "hash", false;
    }
    return *why = NULL, true;
}

#ifdef STUB_BOOT_MAGIC_ADDR
// The bootloader's jump target: the stub's address, once it may run. A stub older than the
// one this bootloader was built with (STUB_VERSION) does not. The "stay in DFU" request is
// the bootloader's own (boot_config.h's OMV_BOOT_MAGIC_ADDR, header.h's value), mirrored in
// the board's stub_config.h; `build firmware` checks the two still agree.
uint32_t omv_ota_boot_check(void) {
    port_boot_note();
    #ifdef STUB_BOOT_DEBUG_OPEN
    port_debug_open();
    #endif
    if (!port_secure_boot() ||
        omv_ota_stub_ok((const uint8_t *) STUB_FLASH_ORIGIN, STUB_FLASH_LENGTH, STUB_VERSION, NULL)) {
        return STUB_FLASH_ORIGIN;
    }
    volatile uint32_t *magic = (volatile uint32_t *) STUB_BOOT_MAGIC_ADDR;
    *magic = STUB_BOOT_MAGIC_VALUE;
    __asm volatile ("dsb 0xF" ::: "memory");
    *(volatile uint32_t *) 0xE000EF68U = (uint32_t) magic;          // SCB->DCCMVAC: to memory
    __asm volatile ("dsb 0xF" ::: "memory");
    *(volatile uint32_t *) 0xE000ED0CU = 0x05FA0004U;               // SCB->AIRCR: SYSRESETREQ
    __asm volatile ("dsb 0xF" ::: "memory");
    for (;;) {
    }
}
#endif

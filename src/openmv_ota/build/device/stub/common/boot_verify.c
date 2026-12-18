/*
 * OpenMV boot stub -- the bootloader's check of the stub.
 *
 * Not part of the stub. `build firmware` compiles this file, with the same roots the stub
 * bakes in, into one object the bootloader links. On the STM32 boards the bootloader is
 * OpenMV's: the OTA build's board overlay adds the object to its link and turns its jump into
 * a call to omv_ota_boot_check(). On the i.MX RT it is OpenMV's build of NXP's flashloader,
 * which asks two hooks instead (STUB_BOOT_SBL, at the end). The boot ROM checks the
 * bootloader, the bootloader checks the stub, the stub checks every slot: on a chip that
 * holds a secure boot key, no stage runs code the previous one did not verify.
 *
 * On such a chip the bootloader jumps to the stub only if the stub's footer
 * (openmv_ota.ota.stub_footer) verifies: a factory certificate from one of the project's
 * roots, the certified key's signature over the footer, the code hashing to what the footer
 * names, this project's product and a stub at least BOOT_MIN_STUB (the stub the bootloader
 * was built with, so an older signed stub cannot come back). Where the board keeps a lock
 * floor it is also the stub the camera pinned, or one whose certificate's epoch is the lock
 * floor's or above (lockfloor.h): a factory key the project has retired seals no stub a
 * locked camera runs, and the camera's own stub, sealed before, still runs. Otherwise the bootloader asks
 * itself for DFU and resets: it then waits in DFU, without its timeout, until a download
 * ends with a reset. DFU stays open on a closed chip; what it takes, nothing runs, and it
 * reads nothing back.
 *
 * A chip without a secure boot key jumps as it always has: the check costs nothing there.
 */
#include "stub.h"
#include "port.h"
#include "sha256.h"
#include "p256-m.h"
#include "lockfloor.h"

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
_Static_assert(LOCK_PIN_HASH_AT(0U, 0x1000U) == 0x1000U - FOOTER_SIZE + FOOTER_HEADER, "pin hash");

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

#ifdef STUB_LOCK_FLOOR_ADDR
// Whether the stub whose code hashes to ``digest``, certified at ``epoch``, is the one the
// camera pinned, or is at the lock floor's epoch or above (lockfloor.h). Each entry is read on
// its own: one that cannot be read is no entry, as in the stub.
static bool boot_stub_current(uint32_t epoch, const uint8_t digest[32]) {
    static uint8_t area[LOCK_AREA_SIZE] __attribute__((aligned(4)));
    bool floor_ok[LOCK_FLOOR_ENTRIES], pin_ok[LOCK_PIN_ENTRIES], pinned;
    uint8_t pin[LOCK_PIN_HASH];
    for (uint32_t i = 0; i < LOCK_FLOOR_ENTRIES; i++) {
        floor_ok[i] = port_boot_read(STUB_LOCK_FLOOR_ADDR + i * LOCK_FLOOR_ENTRY,
                                     area + i * LOCK_FLOOR_ENTRY, LOCK_FLOOR_ENTRY) == 0;
    }
    for (uint32_t i = 0; i < LOCK_PIN_ENTRIES; i++) {
        pin_ok[i] = port_boot_read(STUB_LOCK_FLOOR_ADDR + LOCK_PIN_OFFSET + i * LOCK_PIN_ENTRY,
                                   area + LOCK_PIN_OFFSET + i * LOCK_PIN_ENTRY, LOCK_PIN_ENTRY) == 0;
    }
    lock_pin_parse(area + LOCK_PIN_OFFSET, pin_ok, STUB_LOCK_FLOOR_BLANK, pin, &pinned);
    if (pinned && memcmp(pin, digest, LOCK_PIN_HASH) == 0) {
        return true;
    }
    lock_floor_t floor;
    lock_floor_parse(area, floor_ok, STUB_LOCK_FLOOR_BLANK, &floor);
    return epoch >= floor.epoch;
}
#endif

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
    #ifdef STUB_LOCK_FLOOR_ADDR
    if (!boot_stub_current(cert.epoch, digest)) {
        return *why = "stub-epoch", false;
    }
    #endif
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
    *(volatile uint32_t *) 0xE000EDFCU &= ~(1U << 24);              // DEMCR.TRCENA off: with
                                                                    // it on, an Alif core spins
                                                                    // in the reset (as openmv's
                                                                    // own entry to DFU says)
    __asm volatile ("dsb 0xF" ::: "memory");
    *(volatile uint32_t *) 0xE000EF68U = (uint32_t) magic;          // SCB->DCCMVAC: to memory
    __asm volatile ("dsb 0xF" ::: "memory");
    *(volatile uint32_t *) 0xE000ED0CU = 0x05FA0004U;               // SCB->AIRCR: SYSRESETREQ
    __asm volatile ("dsb 0xF" ::: "memory");
    for (;;) {
    }
}

// A DFU upload: the host reading a partition back. TinyUSB asks this for each block, and the
// bootloader's own answer goes by the second name in an OTA build (`build firmware` renames it
// in the overlay's boot_config.h). A closed chip gives out a short frame of zeros
// (dfu_upload_refused, port.h), which the host sees as the end of an empty partition; it does
// not count as DFU traffic either, so the bootloader still times out and boots.
uint16_t omv_ota_tree_upload(uint8_t alt, uint16_t block, uint8_t *data, uint16_t length);

uint16_t tud_dfu_upload_cb(uint8_t alt, uint16_t block, uint8_t *data, uint16_t length) {
    if (port_secure_boot_dfu()) {
        return dfu_upload_refused(data, length);
    }
    return omv_ota_tree_upload(alt, block, data, length);
}
#endif

#ifdef STUB_BOOT_SBL
// The i.MX RT bootloader (OpenMV's build of NXP's flashloader, openmv_rt_bootloader) asks two
// hooks (its bl_omv_hooks.h). The ROM runs it from flash; it serves the host's blhost commands
// and, once the host is quiet, jumps to the stub's vector table at STUB_FLASH_HEAD_OFFSET.

// Whether it may jump. On false it keeps serving the host, without its timeout, as when there
// is no application at all. The vector table it reads must be inside what the footer hashes.
// First, on any chip, HAB's verdict on the bootloader is kept for the firmware (port_boot_note).
bool omv_sbl_app_ok(uint32_t applicationAddress) {
    (void) applicationAddress;      // read from the vector table, which the hash covers
    port_boot_note();
    if (!port_secure_boot()) {
        return true;
    }
    const uint8_t *sector = (const uint8_t *) STUB_FLASH_ORIGIN;
    if (!omv_ota_stub_ok(sector, STUB_FLASH_LENGTH, STUB_VERSION, NULL)) {
        return false;
    }
    footer_header_t h;
    memcpy(&h, sector + STUB_FLASH_LENGTH - FOOTER_SIZE, sizeof(h));
    return h.image_size >= STUB_FLASH_HEAD_OFFSET + 8U;
}

// The flashloader's command tags (its bl_command.h): the ones a closed chip still answers.
#define SBL_CMD_FLASH_ERASE_REGION  (0x02U)
#define SBL_CMD_WRITE_MEMORY        (0x04U)
#define SBL_CMD_FILL_MEMORY         (0x05U)
#define SBL_CMD_GET_PROPERTY        (0x07U)
#define SBL_CMD_RESET               (0x0BU)
#define SBL_CMD_CONFIGURE_MEMORY    (0x11U)
#define SBL_MEMORY_DEFAULT          (0U)    // the memory id the address selects
#define SBL_MEMORY_FLEXSPI_NOR      (9U)

static bool sbl_within(uint32_t addr, uint32_t len, uint32_t start, uint32_t end) {
    return addr >= start && addr <= end && len <= end - addr;
}

#ifdef STUB_LOCK_FLOOR_ADDR
// Whether an erase or a write reaches the lock floor's sector (lockfloor.h), which only the stub
// writes: a host that erased it, or programmed zeros over an entry, would take the floor down.
// Any byte of the sector counts, and so does an empty range that starts in it. An erase that
// the flashloader rounds out to whole sectors reaches it only if its range has a byte there.
#define SBL_FLOOR_START     (STUB_LOCK_FLOOR_ADDR & ~(STUB_FLASH_BLOCK - 1U))
static bool sbl_hits_floor(uint32_t addr, uint32_t len) {
    return addr < SBL_FLOOR_START + STUB_FLASH_BLOCK && addr + (len ? len : 1U) > SBL_FLOOR_START;
}
#endif

// Whether a write reaches the flash's first sector, the FlexSPI configuration block's: the ROM
// runs its sequences to set the flash up before it authenticates anything, and the stub erases
// and programs the flash with its lookup table, so a block the host wrote could aim the stub's
// erase at the lock floor. The host erases the sector and has the bootloader write the block
// from an option word (configure-memory); it never writes one itself.
static bool sbl_hits_fcb(uint32_t addr) {
    return addr < STUB_XIP_BASE + STUB_FLASH_BLOCK;
}

// Whether a command may run, given the packet (tag, flags, reserved, parameter count, then
// that many little-endian words). On a closed chip the host can only do what flashing a
// camera takes -- erase and write the flash, ask the properties, reset, set the flash up from
// one option word -- and nothing that reads memory, runs code, reaches RAM or a peripheral, or
// touches a fuse: what it writes, the ROM (the bootloader), this check (the stub) and the stub
// (the slots) still verify before anything runs. Nor does it erase or write the lock floor's
// sector, the one part of the flash no verify covers, or write the FlexSPI configuration block.
bool omv_sbl_command_allowed(const uint8_t *packet, uint32_t length) {
    if (!port_secure_boot()) {
        return true;
    }
    if (length < 4U) {
        return false;
    }
    uint32_t n = packet[3];
    if (length < 4U + 4U * n) {
        return false;
    }
    uint32_t p[3] = { 0, 0, SBL_MEMORY_DEFAULT };
    for (uint32_t i = 0; i < n && i < 3U; i++) {
        memcpy(&p[i], packet + 4U + 4U * i, sizeof(p[i]));
    }
    switch (packet[0]) {
        case SBL_CMD_GET_PROPERTY:
        case SBL_CMD_RESET:
            return true;
        // The recovery path, where the ROM's serial download runs the bootloader from RAM with
        // the flash not yet set up: one option word at STUB_SBL_CONFIG_ADDR (scratch the
        // bootloader neither runs from nor keeps data in), and the FlexSPI configured from it.
        case SBL_CMD_FILL_MEMORY:
            return n >= 2U && p[0] == STUB_SBL_CONFIG_ADDR && p[1] == 4U;
        case SBL_CMD_CONFIGURE_MEMORY:
            return n >= 2U && p[0] == SBL_MEMORY_FLEXSPI_NOR && p[1] == STUB_SBL_CONFIG_ADDR;
        case SBL_CMD_FLASH_ERASE_REGION:
        case SBL_CMD_WRITE_MEMORY:
            if (n < 2U || (p[2] != SBL_MEMORY_DEFAULT && p[2] != SBL_MEMORY_FLEXSPI_NOR) ||
                !sbl_within(p[0], p[1], STUB_XIP_BASE, STUB_XIP_BASE + STUB_FLASH_SIZE)) {
                return false;
            }
            #ifdef STUB_LOCK_FLOOR_ADDR
            if (sbl_hits_floor(p[0], p[1])) {
                return false;
            }
            #endif
            if (packet[0] == SBL_CMD_WRITE_MEMORY && sbl_hits_fcb(p[0])) {
                return false;
            }
            return true;
        default:
            return false;
    }
}
#endif

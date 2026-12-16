/*
 * OpenMV boot stub -- what a port provides.
 *
 * Flash addresses are absolute (the memory-mapped/XIP view). A port starts in
 * "mapped" mode, where port_flash_read() is a copy out of the memory map and the
 * flash controller is untouched. port_flash_prog_begin() switches to indirect
 * (programming) mode; reads still work, and erase/write become available.
 * port_flash_prog_end() returns to the memory map and drops any cached view.
 */
#ifndef STUB_PORT_H
#define STUB_PORT_H

#include <stdint.h>
#include <stdbool.h>
#include "stub_config.h"

int port_init(void);
void port_jump(uint32_t addr) __attribute__((noreturn));
uint32_t port_ticks_ms(void);
void port_led(bool on);
void port_led_blink(uint32_t interval_ms);
void port_cache_clean(const void *p, uint32_t n);   // write back dirty cache lines

int port_flash_read(uint32_t addr, uint8_t *buf, uint32_t size);
int port_flash_prog_begin(void);
int port_flash_prog_end(void);
int port_flash_erase(uint32_t addr);                                 // one STUB_FLASH_BLOCK
int port_flash_write(uint32_t addr, const uint8_t *buf, uint32_t size);   // 16-byte units, no erase

// A firmware area that is ciphertext at rest (a board that defines STUB_CRYPT_START and
// STUB_CRYPT_END): the chip deciphers it as it reads the memory map, and in programming
// mode port_flash_read/write apply the same cipher themselves, so everything above the
// port sees and hands over plaintext. The key is the chip's own; the tweak says which
// install the area holds (install.c derives it), and NULL shows the area as it is stored.
#define PORT_CRYPT_TWEAK_SIZE   (10)
#ifdef STUB_CRYPT_START
int port_crypt_select(const uint8_t *tweak);        // 0, or -1 (the area must then not be trusted)
#else
static inline int port_crypt_select(const uint8_t *tweak) {
    (void) tweak;
    return 0;
}
#endif
// A board that keeps the booted slot encrypted (STUB_SLOT_CRYPT), with the firmware area or
// without it (the AE3: its firmware is in the chip's own MRAM, its slots on a part beside
// it): the ciphered range [start, end) of the slot, under the slot's tweak; NULL maps
// nothing there.
#if defined(STUB_CRYPT_START) || defined(STUB_SLOT_CRYPT)
int port_crypt_init(void);                          // the chip's key: 0, or -1 if it has none to give
int port_crypt_slot_select(const uint8_t *tweak, uint32_t start, uint32_t end);
void port_crypt_lock(void);                         // nothing may change it until the next reset
int port_flash_read_stored(uint32_t addr, uint8_t *buf, uint32_t size);   // programming mode: the bytes as the part holds them
#else
static inline int port_crypt_init(void) {
    return 0;
}
static inline void port_crypt_lock(void) {
}
static inline int port_crypt_slot_select(const uint8_t *tweak, uint32_t start, uint32_t end) {
    (void) tweak;
    (void) start;
    (void) end;
    return 0;
}
#endif
// A board whose key is not the chip's but the camera's own, made by the firmware on its
// first boot (STUB_CRYPT_KEY_LATE): until it exists nothing can be ciphered, and the slots
// run as they were flashed.
#ifdef STUB_CRYPT_KEY_LATE
bool port_crypt_keyed(void);
#else
static inline bool port_crypt_keyed(void) {
    return true;
}
#endif

// Does the chip hold a secure boot key (STUB_SECURE_BOOT_FUSES: a port that can tell)?
// Then every stage is signed, and the stub boots nothing that did not come from a slot it
// verified. STUB_SECURE_BOOT_FORCE answers yes on any board: the same path, for a bench
// that cannot burn fuses.
#if defined(STUB_SECURE_BOOT_FORCE)
static inline bool port_secure_boot(void) {
    return true;
}
#elif defined(STUB_SECURE_BOOT_FUSES)
bool port_secure_boot(void);
#else
static inline bool port_secure_boot(void) {
    return false;
}
#endif

// The same question, asked by a bootloader that is serving DFU.
#if defined(STUB_SECURE_BOOT_DFU) && !defined(STUB_SECURE_BOOT_FORCE)
bool port_secure_boot_dfu(void);
#else
static inline bool port_secure_boot_dfu(void) {
    return port_secure_boot();
}
#endif

// What a closed chip's bootloader answers a DFU upload: a short frame of zeros, which ends the
// host's read of an empty partition. Not an empty one: the AE3's USB driver (MicroPython's
// tusb_alif_dcd.c) takes an empty control IN for the status stage and never sends the data
// stage the host waits on, so the host's read hangs and the bootloader takes no more requests
// while it stays in DFU. The bootloader ends a partition with the same four bytes
// (boot/src/common/dfu.c).
// The buffer is TinyUSB's, which still holds the last block: the frame is written, not left.
#define DFU_UPLOAD_REFUSED  (4U)
static inline uint16_t dfu_upload_refused(uint8_t *data, uint16_t length) {
    uint16_t n = length < DFU_UPLOAD_REFUSED ? length : DFU_UPLOAD_REFUSED;
    for (uint16_t i = 0; i < n; i++) {
        data[i] = 0;
    }
    return n;
}

// Is the chip CLOSED: does its boot ROM now run only a bootloader the project's keys sign (the
// N6's life cycle in fuse word 18, the RT1062's SEC_CONFIG[1], the AE3's SE life cycle)? That
// is where the device lockdown (common/lockdown.c) starts, not at the key hash alone: with
// the hash burned and the ROM still open, whoever holds the camera reflashes it with firmware
// of their own, so a lockdown there would protect nothing, and `flash lockdown` still has its
// last fuses to burn over the REPL the lockdown takes away. A chip whose fuses cannot be read
// counts as closed, as for port_secure_boot. Forced, yes, as port_secure_boot.
#if defined(STUB_SECURE_BOOT_FORCE)
static inline bool port_secure_closed(void) {
    return true;
}
#elif defined(STUB_SECURE_BOOT_FUSES)
bool port_secure_closed(void);
#else
static inline bool port_secure_closed(void) {
    return false;
}
#endif

// The bootloader's read of the lock area (lockfloor.h; boot_verify.c reads the stub pin and the
// lock floor out of it): 0, or -1 for bytes it cannot read. On most chips the area reads as
// memory. A port whose flash faults on a read -- the H743, where a word a power cut tore fails
// its ECC -- supplies its own (STUB_BOOT_READ_PORT), and so does a host test.
#if defined(STUB_BOOT_READ_PORT)
int port_boot_read(uint32_t addr, uint8_t *buf, uint32_t len);
#else
static inline int port_boot_read(uint32_t addr, uint8_t *buf, uint32_t len) {
    const volatile uint8_t *p = (const volatile uint8_t *) (uintptr_t) addr;
    for (uint32_t i = 0; i < len; i++) {
        buf[i] = p[i];
    }
    return 0;
}
#endif

// The bootloader's check of the stub (boot_verify.c), on a port whose bootloader has one: keep
// the boot ROM's verdict on the bootloader where the firmware can read it, and open debug on a
// closed chip when the project asks (STUB_BOOT_DEBUG_OPEN).
void port_boot_note(void);
void port_debug_open(void);

int port_uart_init(uint32_t id, uint32_t baud);                     // -1: unknown id
void port_uart_putc(char c);
int port_wdt_start(uint32_t id, uint32_t timeout_ms);               // -1: unknown id
void port_wdt_kick(void);                                           // reload it if it runs, else nothing

#endif // STUB_PORT_H

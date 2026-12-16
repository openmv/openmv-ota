/*
 * OpenMV boot stub -- the lock floor: a rollback floor a locked camera keeps out of DFU's reach.
 *
 * A slot's rollback and epoch floors live in its own status sector, beside the slot, where a
 * closed chip's bootloader still writes over DFU (it takes images there, and the stub checks
 * what boots). Whoever holds the camera can wipe those floors with the slot and write an older
 * release, signed and so bootable -- one from before the device lockdown opens the REPL, which
 * reads the camera's keys. A confirmed slot skips the floors outright. So on a chip that only
 * runs signed code (port_secure_boot()) the stub keeps one more floor in the key area's second
 * slot, which no bootloader's DFU partition reaches, and refuses every slot below it, confirmed
 * or not: the lock floor.
 *
 * It trails one release, so the A/B fallback stands: each boot the stub raises it to the older
 * of the slots that are confirmed and verify (what a fallback could still boot), never higher.
 * Raising appends an entry; it never erases. Eight entries, so eight raises; then it stays.
 *
 * An entry: "OMVF", u64 key, u64 ~key, u32 epoch, u32 ~epoch, u32 0 -- 32 bytes, one write unit
 * on every board (the H7's flash word). The key is what the rollback floor compares (the
 * payload version, or the publish counter on a platform stub); the epoch, the certificate's.
 * The floor is the highest valid entry; a torn one (a power cut while it was written) is no
 * entry, and is never written again.
 *
 * THE STUB PIN, the next 256 bytes. The bootloader checks the stub against the project's roots,
 * but a factory key the project has retired still certifies: whoever holds one could seal a
 * stub that reads the keys out and write it over USB. The stub never updates in the field, so
 * the bootloader cannot hold the stub to the lock floor's epoch either: once a factory key is
 * retired, every camera's own stub is below it. So the stub pins itself: on a chip that runs
 * only signed code it records its code's hash (its footer's) here, and the bootloader runs the
 * pinned stub as it always has and any other stub only if its certificate's epoch is the lock
 * floor's or above (boot_verify.c). A stub written at a desk with the project's current keys
 * runs, and pins itself in turn.
 *
 * A pin entry: "OMVP", the hash's first 24 bytes, 4 zero bytes, then those 24 bytes'
 * complement and 8 zero bytes -- 64 bytes, two write units on the H7, so a torn one fails its
 * complement. The pin is the last valid entry (the stub appends at the first blank one); four
 * entries, then the last pin stays and another stub runs on its epoch alone.
 */
#ifndef STUB_LOCKFLOOR_H
#define STUB_LOCKFLOOR_H

#include <stdbool.h>
#include <stdint.h>

#define LOCK_FLOOR_ENTRY            (32)
#define LOCK_FLOOR_ENTRIES          (8)
#define LOCK_FLOOR_SIZE             (LOCK_FLOOR_ENTRY * LOCK_FLOOR_ENTRIES)
#define LOCK_FLOOR_MAGIC            (0x46564D4FU)       // "OMVF", little-endian

#define LOCK_PIN_OFFSET             (LOCK_FLOOR_SIZE)   // after the floor's entries
#define LOCK_PIN_ENTRY              (64)
#define LOCK_PIN_ENTRIES            (4)
#define LOCK_PIN_SIZE               (LOCK_PIN_ENTRY * LOCK_PIN_ENTRIES)
#define LOCK_PIN_HASH               (24)
#define LOCK_PIN_MAGIC              (0x50564D4FU)       // "OMVP", little-endian
#define LOCK_AREA_SIZE              (LOCK_FLOOR_SIZE + LOCK_PIN_SIZE)

// Where a stub's sector keeps its code's hash: its footer's (the last 512 bytes, the hash past
// a 32-byte header; openmv_ota.ota.stub_footer, boot_verify.c).
#define LOCK_PIN_HASH_AT(origin, length)    ((origin) + (length) - 512U + 32U)

// Blank, as the area's memory reads it: erased NOR and flash are 0xFF; the AE3's MRAM, zeros
// (its stub_config.h says so).
#ifndef STUB_LOCK_FLOOR_BLANK
#define STUB_LOCK_FLOOR_BLANK       (0xFF)
#endif

typedef struct {
    uint64_t key;
    uint32_t epoch;
} lock_floor_t;

// The floor the entries in ``area`` hold (zero where none is valid), and the index of the
// first entry that is wholly ``blank`` and was read (``readable[i]``) -- the one the next raise
// takes -- or -1 when none is left.
int lock_floor_parse(const uint8_t area[LOCK_FLOOR_SIZE], const bool readable[LOCK_FLOOR_ENTRIES],
                     uint8_t blank, lock_floor_t *floor);

// The entry that records ``floor``.
void lock_floor_entry(uint8_t out[LOCK_FLOOR_ENTRY], const lock_floor_t *floor);

// Whether ``want`` raises ``cur`` (either field higher); ``next`` the higher of each.
bool lock_floor_raise(const lock_floor_t *cur, const lock_floor_t *want, lock_floor_t *next);

// The floor the slots ask for: the lower key and the lower epoch of those that are ``kept``
// (confirmed, and they verify) -- what a fallback could still boot. False when none is.
bool lock_floor_fallback(const lock_floor_t slots[2], const bool kept[2], lock_floor_t *want);

// The hash the pin entries in ``area`` hold (``*pinned``: whether any is valid; the last), and
// the index of the first entry that is wholly ``blank`` and was read -- the one the next pin
// takes -- or -1 when none is left.
int lock_pin_parse(const uint8_t area[LOCK_PIN_SIZE], const bool readable[LOCK_PIN_ENTRIES],
                   uint8_t blank, uint8_t pin[LOCK_PIN_HASH], bool *pinned);

// The entry that pins ``hash``.
void lock_pin_entry(uint8_t out[LOCK_PIN_ENTRY], const uint8_t hash[LOCK_PIN_HASH]);

#endif // STUB_LOCKFLOOR_H

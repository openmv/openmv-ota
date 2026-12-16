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
 */
#ifndef STUB_LOCKFLOOR_H
#define STUB_LOCKFLOOR_H

#include <stdbool.h>
#include <stdint.h>

#define LOCK_FLOOR_ENTRY            (32)
#define LOCK_FLOOR_ENTRIES          (8)
#define LOCK_FLOOR_SIZE             (LOCK_FLOOR_ENTRY * LOCK_FLOOR_ENTRIES)
#define LOCK_FLOOR_MAGIC            (0x46564D4FU)       // "OMVF", little-endian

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

#endif // STUB_LOCKFLOOR_H

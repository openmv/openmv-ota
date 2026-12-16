/*
 * OpenMV boot stub -- the lock floor's entries (lockfloor.h has the design). Pure C over a
 * buffer: the stub reads the key area's slot into it and writes the entry it is given.
 */
#include <string.h>

#include "lockfloor.h"

static uint32_t rd32(const uint8_t *p) {
    return (uint32_t) p[0] | ((uint32_t) p[1] << 8) | ((uint32_t) p[2] << 16) | ((uint32_t) p[3] << 24);
}

static uint64_t rd64(const uint8_t *p) {
    return (uint64_t) rd32(p) | ((uint64_t) rd32(p + 4) << 32);
}

static void wr32(uint8_t *p, uint32_t v) {
    for (uint32_t i = 0; i < 4; i++) {
        p[i] = (uint8_t) (v >> (8 * i));
    }
}

static void wr64(uint8_t *p, uint64_t v) {
    wr32(p, (uint32_t) v);
    wr32(p + 4, (uint32_t) (v >> 32));
}

int lock_floor_parse(const uint8_t area[LOCK_FLOOR_SIZE], const bool readable[LOCK_FLOOR_ENTRIES],
                     uint8_t blank, lock_floor_t *floor) {
    int free_at = -1;
    floor->key = 0;
    floor->epoch = 0;
    for (int i = 0; i < LOCK_FLOOR_ENTRIES; i++) {
        if (!readable[i]) {
            continue;                   // a word that faults: no entry, and never written again
        }
        const uint8_t *e = area + i * LOCK_FLOOR_ENTRY;
        bool is_blank = true;
        for (uint32_t j = 0; j < LOCK_FLOOR_ENTRY; j++) {
            is_blank = is_blank && e[j] == blank;
        }
        if (is_blank) {
            if (free_at < 0) {
                free_at = i;
            }
            continue;
        }
        uint64_t key = rd64(e + 4);
        uint32_t epoch = rd32(e + 20);
        if (rd32(e) != LOCK_FLOOR_MAGIC || (key ^ rd64(e + 12)) != UINT64_MAX ||
            (epoch ^ rd32(e + 24)) != UINT32_MAX) {
            continue;                   // torn: no entry
        }
        if (key > floor->key) {
            floor->key = key;
        }
        if (epoch > floor->epoch) {
            floor->epoch = epoch;
        }
    }
    return free_at;
}

void lock_floor_entry(uint8_t out[LOCK_FLOOR_ENTRY], const lock_floor_t *floor) {
    memset(out, 0, LOCK_FLOOR_ENTRY);
    wr32(out, LOCK_FLOOR_MAGIC);
    wr64(out + 4, floor->key);
    wr64(out + 12, ~floor->key);
    wr32(out + 20, floor->epoch);
    wr32(out + 24, ~floor->epoch);
}

bool lock_floor_raise(const lock_floor_t *cur, const lock_floor_t *want, lock_floor_t *next) {
    next->key = (want->key > cur->key) ? want->key : cur->key;
    next->epoch = (want->epoch > cur->epoch) ? want->epoch : cur->epoch;
    return next->key != cur->key || next->epoch != cur->epoch;
}

bool lock_floor_fallback(const lock_floor_t slots[2], const bool kept[2], lock_floor_t *want) {
    bool any = false;
    want->key = UINT64_MAX;
    want->epoch = UINT32_MAX;
    for (int i = 0; i < 2; i++) {
        if (kept[i]) {
            want->key = (slots[i].key < want->key) ? slots[i].key : want->key;
            want->epoch = (slots[i].epoch < want->epoch) ? slots[i].epoch : want->epoch;
            any = true;
        }
    }
    return any;
}

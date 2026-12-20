/*
 * OpenMV boot stub -- the camera's own flash key. See flash_key.h.
 */
#include <string.h>
#include "flash_key.h"

static const uint8_t flash_key_magic[5] = { 'O', 'M', 'V', 'F', 1 };

bool flash_key_read(const uint8_t *area, uint8_t key[16]) {
    for (uint32_t off = 0; off < FLASH_KEY_AREA; off += FLASH_KEY_PLACE) {
        const uint8_t *p = area + off;
        if (memcmp(p, flash_key_magic, sizeof(flash_key_magic)) != 0) {
            continue;
        }
        bool ok = true;
        for (uint32_t i = 0; i < 16; i++) {
            if ((uint8_t) ~p[32 + i] != p[48 + i]) {
                ok = false;
            }
        }
        if (ok) {
            memcpy(key, p + 32, 16);
            return true;
        }
    }
    return false;
}

bool flash_key_load(flash_key_read_t read, uint8_t key[16]) {
    uint8_t area[FLASH_KEY_AREA];
    for (uint32_t off = 0; off < FLASH_KEY_AREA; off += FLASH_KEY_PLACE) {
        if (read(off, area + off, FLASH_KEY_PLACE) != 0) {
            memset(area + off, 0, FLASH_KEY_PLACE);     // no commit word: passed over
        }
    }
    bool found = flash_key_read(area, key);
    memset(area, 0, sizeof(area));
    return found;
}

static const uint8_t flash_key_bind_label[16] = {
    'o', 'm', 'v', '-', 'f', 'l', 'a', 's', 'h', '-', 'b', 'i', 'n', 'd', '-', '1'
};

static bool flash_key_blank(const uint8_t *p, uint32_t n, uint8_t blank) {
    bool is_blank = true;
    for (uint32_t i = 0; i < n; i++) {
        is_blank = is_blank && p[i] == blank;
    }
    return is_blank;
}

void flash_key_bind_input(const uint8_t key[16], uint8_t out[32]) {
    memcpy(out, flash_key_bind_label, 16);
    memcpy(out + 16, key, 16);
}

int flash_key_record_word6(flash_key_read_t read, flash_key_sha256_t sha256, uint8_t blank,
                           uint8_t word[FLASH_KEY_RECORD_WORD]) {
    static uint8_t rec[FLASH_KEY_RECORD_SLOT];
    const uint32_t body = 7 * FLASH_KEY_RECORD_WORD;
    uint32_t slots = FLASH_KEY_RECORD_AREA / FLASH_KEY_RECORD_SLOT - FLASH_KEY_RECORD_RESERVED;
    int found = 0;
    bool damaged = false;
    for (uint32_t i = 0; i < slots; i++) {
        uint32_t off = FLASH_KEY_RECORD_AREA - (i + 1) * FLASH_KEY_RECORD_SLOT;
        bool body_ok = read(off, rec, body) == 0;
        bool check_ok = read(off + body, rec + body, FLASH_KEY_RECORD_WORD) == 0;
        bool check_blank = check_ok && flash_key_blank(rec + body, FLASH_KEY_RECORD_WORD, blank);
        if (check_blank && body_ok && flash_key_blank(rec, body, blank)) {
            break;                                  // blank: written in order, nothing past it
        }
        if (check_blank) {
            continue;                               // cut off before its check: never used
        }
        uint8_t digest[32];
        damaged = !body_ok || !check_ok;
        if (!damaged) {
            sha256(rec, body, digest);
            damaged = memcmp(digest, rec + body, sizeof(digest)) != 0;
        }
        if (!damaged) {
            memcpy(word, rec + 6 * FLASH_KEY_RECORD_WORD, FLASH_KEY_RECORD_WORD);
            found = 1;
        }
    }
    memset(rec, 0, sizeof(rec));                    // it held private keys
    return damaged ? -1 : found;
}

bool flash_key_bound(const uint8_t key[16], flash_key_read_t read, flash_key_sha256_t sha256,
                     uint8_t blank) {
    uint8_t word[FLASH_KEY_RECORD_WORD], in[32], want[32];
    if (flash_key_record_word6(read, sha256, blank, word) != 1 ||
        flash_key_blank(word, sizeof(word), blank)) {
        return true;
    }
    flash_key_bind_input(key, in);
    sha256(in, sizeof(in), want);
    memset(in, 0, sizeof(in));
    return memcmp(want, word, sizeof(want)) == 0;
}

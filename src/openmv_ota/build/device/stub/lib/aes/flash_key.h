/*
 * OpenMV boot stub -- the camera's own flash key, on a board whose chip has none to give.
 *
 * Sixteen random bytes the firmware makes on the camera's first boot and keeps in the first
 * 256 bytes of the board's key area, which is inside the chip (the AE3's MRAM, the H7's
 * internal flash): four 64-byte places, the first complete one being the key. A place is
 * two 32-byte words, each programmed once,
 *
 *   word 0   "OMVF", version 1, zeros           written LAST: it commits the place
 *   word 1   the key, then its bitwise complement
 *
 * so a write a power cut stopped is a place that never counts, and the next one is used.
 * No hardware in here: it builds for the host as it is.
 *
 * THE BINDING. The key area is in memory the chip keeps, but on the AE3 something other than
 * the firmware can write it: the Secure Enclave's UART lands an MRAM image before it checks
 * the image's signature (proven on a locked AE3, 2026-12-15). A flash key put there by someone
 * who knows it would leave every slot the camera writes from then on -- the next app the cloud
 * sends it -- on the external flash part under that key. So a key record made where the
 * camera has a flash key carries the key's binding in its word 6 (openmv_se.soft): the SHA-256
 * of a label and the key. The record's check (word 7, a SHA-256 over the keys themselves)
 * seals it: no one who cannot read the keys can change it, and a record someone else makes
 * holds keys of their own, to which nothing sealed is sent. The firmware ciphers nothing under
 * a key the newest record does not bind (flash_crypt.c, flash_key_bound). The binding trusts
 * the key there when the record is made: keys made after someone wrote the key area (before a
 * camera's first provisioning, or after its records were wiped) bind the key they left.
 */
#ifndef STUB_FLASH_KEY_H
#define STUB_FLASH_KEY_H

#include <stdbool.h>
#include <stdint.h>

#define FLASH_KEY_AREA              (256)       // the bytes of the key area the flash key lives in
#define FLASH_KEY_PLACE             (64)

// The camera's flash key out of the first FLASH_KEY_AREA bytes of its key area: true and
// the key, or false if no place there is complete.
bool flash_key_read(const uint8_t *area, uint8_t key[16]);

// The key records (openmv_se.soft): 256-byte slots of eight 32-byte words over the 4 KiB key
// area, the lowest three not records (the flash key, the lock floor, the stub pin).
#define FLASH_KEY_RECORD_AREA       (4096)
#define FLASH_KEY_RECORD_SLOT       (256)
#define FLASH_KEY_RECORD_WORD       (32)
#define FLASH_KEY_RECORD_RESERVED   (3)
#define FLASH_KEY_BIND_SIZE         (32)

// Reads ``len`` bytes of the key area at ``off``: 0, or nonzero for bytes it cannot read (an
// H7 flash word a power cut tore). And a SHA-256.
typedef int (*flash_key_read_t)(uint32_t off, uint8_t *dst, uint32_t len);
typedef void (*flash_key_sha256_t)(const uint8_t *msg, uint32_t len, uint8_t out[32]);

// The flash key as flash_key_read finds it, out of the key area as ``read`` gives it, a place
// at a time: a place it cannot read (an H7 flash word a power cut tore while boot.py made the
// key) never counts, as a place whose commit word was never written does not, and the key in
// the place after it is found.
bool flash_key_load(flash_key_read_t read, uint8_t key[16]);

// What a binding is the SHA-256 of: the label "omv-flash-bind-1", then the key.
void flash_key_bind_input(const uint8_t key[16], uint8_t out[32]);

// Word 6 of the newest key record, found as openmv_se.soft finds it (top down, to the first
// blank slot; a slot cut off before its check is skipped): 1 and the word; 0 with no record;
// -1 when the newest one is damaged or cannot be read (the camera has no keys then).
int flash_key_record_word6(flash_key_read_t read, flash_key_sha256_t sha256, uint8_t blank,
                           uint8_t word[FLASH_KEY_RECORD_WORD]);

// Whether the firmware may cipher under ``key``: the newest key record binds it, or binds no
// key (made before bindings, or on a camera whose newest record is no record it can use).
bool flash_key_bound(const uint8_t key[16], flash_key_read_t read, flash_key_sha256_t sha256,
                     uint8_t blank);

#endif // STUB_FLASH_KEY_H

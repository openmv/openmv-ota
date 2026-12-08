/*
 * OpenMV boot stub -- the STM32N6's secure boot gate.
 *
 * Shared by the stub (port.h) and the bootloader's check of the stub (common/boot_verify.c),
 * so the two never disagree on whether a chip is closed: a secure boot key is in the fuses
 * when the hash of the key table the boot ROM checks the bootloader against is (fuse words
 * 160-167), or the bits that make the ROM refuse a bootloader that fails the check (fuse word
 * 18, bits 3:0). Either one says the owner has started closing the chip.
 *
 * None of those words is shadowed (BSEC_SFSR0 bit 18 and BSEC_SFSR5 are clear from reset):
 * BSEC_FVRw holds an unshadowed word only after software reloads it from the fuse array, and
 * the read that returns it clears it again (RM0486 4.3.5). So each word is reloaded just
 * before it is read. A word whose reload is sticky-locked, or that reloads with an error,
 * cannot be read, and counts as set: a chip this cannot read is treated as closed. (On an
 * open N6, read on the bench 2026-12-07, none of the nine is reload-locked.)
 *
 * Through BSEC's secure alias: this file is built -mcmse, as the bootloader and the firmware.
 */
#include STM32_HAL_H
#include "stub.h"
#include "port.h"

#if defined(STM32N6) && !defined(STUB_SECURE_BOOT_FORCE)
#include "stm32n6xx_ll_bus.h"

#define RELOAD_ERRORS       (BSEC_OTPSR_DISTURBF | BSEC_OTPSR_DEDF | BSEC_OTPSR_AMEF)
#define RELOAD_SPINS        (1000000U)

// Reload fuse word w and read it into *value; false when it cannot be read.
static bool fuse_word(uint32_t w, uint32_t *value) {
    if (BSEC->SRLOCKx[w / 32U] & (1U << (w % 32U))) {
        return false;
    }
    // A reload: the word's address with PROG and PPLOCK clear (a set PROG would program it).
    BSEC->OTPCR = (BSEC->OTPCR & ~(BSEC_OTPCR_PPLOCK | BSEC_OTPCR_PROG | BSEC_OTPCR_ADDR)) | w;
    for (uint32_t n = 0; BSEC->OTPSR & BSEC_OTPSR_BUSY; n++) {
        if (n == RELOAD_SPINS) {
            return false;
        }
    }
    if (BSEC->OTPSR & RELOAD_ERRORS) {
        return false;
    }
    *value = BSEC->FVRw[w];
    return true;
}

bool port_secure_boot(void) {
    LL_APB4_GRP2_EnableClock(LL_APB4_GRP2_PERIPH_BSEC);
    uint32_t v;
    if (!fuse_word(18, &v) || (v & 0xFU)) {
        return true;
    }
    for (uint32_t w = 160; w < 168; w++) {
        if (!fuse_word(w, &v) || v) {
            return true;
        }
    }
    return false;
}
#endif

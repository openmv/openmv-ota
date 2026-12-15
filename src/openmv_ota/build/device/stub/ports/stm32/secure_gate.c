/*
 * OpenMV boot stub -- the STM32N6's, the STM32H743's and the STM32F427's secure boot gates.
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
 *
 * The H743 (the H7 Plus, the Pure Thermal) and the F427 (the M4) have no secure boot key in a
 * fuse: their gate is readout protection, at the end of this file.
 */
#include STM32_HAL_H
#include "stub.h"
#include "port.h"

#if defined(STM32N6)
#include "stm32n6xx_ll_bus.h"

// The boot ROM's verdict on the bootloader (UM3234, boot context "authStatus": 0 nothing
// checked, 1 failed, 2 succeeded), from the context the ROM leaves at 0x34100000 -- memory
// the stub later copies itself over -- into a BSEC scratch register, which keeps it until the
// next cold boot, for the firmware to read: 'OM' in the top half, the status in the bottom.
// With the key-table hash in fuse words 160-167, 2 is the proof that the bootloader is signed
// by a key of that table: what `flash lockdown` reads before it makes the ROM enforce it.
#define ROM_AUTH_STATUS     (0x34100000U + 0x34U)
#define BOOT_NOTE_TAG       (0x4F4D0000U)

void port_boot_note(void) {
    LL_APB4_GRP2_EnableClock(LL_APB4_GRP2_PERIPH_BSEC);
    BSEC->SCRATCHRx[0] = BOOT_NOTE_TAG | (*(volatile uint32_t *) ROM_AUTH_STATUS & 0xFFFFU);
}

// Debug stays open on a closed chip ([ota].debug = "open"). RM0486 4.3.11 has the boot ROM leave
// it shut there, for signed code to open once per power cycle; on the N6 secure node the ROM
// leaves these same values behind, so debug is open before this runs. Burning the debug_lock
// fuse is what shuts it, and makes both writes do nothing.
void port_debug_open(void) {
    LL_APB4_GRP2_EnableClock(LL_APB4_GRP2_PERIPH_BSEC);
    BSEC->DBGCR = 0xB4B4B400U;
    BSEC->AP_UNLOCK = 0xB4U;
}
#endif

#if defined(STM32N6) && !defined(STUB_SECURE_BOOT_FORCE)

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

// Closed: the ROM refuses a bootloader that fails its check (word 18, bits 3:0, which `flash
// lockdown --step close` burns), or the word cannot be read.
bool port_secure_closed(void) {
    LL_APB4_GRP2_EnableClock(LL_APB4_GRP2_PERIPH_BSEC);
    uint32_t v;
    return !fuse_word(18, &v) || (v & 0xFU);
}

bool port_secure_boot(void) {
    if (port_secure_closed()) {
        return true;
    }
    uint32_t v;
    for (uint32_t w = 160; w < 168; w++) {
        if (!fuse_word(w, &v) || v) {
            return true;
        }
    }
    return false;
}
#endif

#if defined(STM32H7) || defined(STM32F4)
// The STM32H743's gate is readout protection (RDP, FLASH_OPTSR_CUR bits 15:8; the F427's,
// FLASH_OPTCR bits 15:8): 0xAA is level 0, open; anything else -- level 1, which `flash lockdown
// --step close` sets, or level 2 -- is closed. Nothing in the chip checks the bootloader, so what keeps a closed chip's bootloader
// the project's is that at level 1 neither the debug port nor the ROM's DFU reaches the flash,
// and the bootloader's DFU table keeps its own sector read-only. An option byte, not a fuse:
// level 1 goes back to 0 only by a mass erase of the flash, the camera's keys with it.
void port_boot_note(void) {         // no ROM verdict to keep: the ROM checks nothing
}

void port_debug_open(void) {        // at level 1 the debug port reaches no flash: nothing opens
}

#if !defined(STUB_SECURE_BOOT_FORCE)
bool port_secure_closed(void) {
    #if defined(STM32H7)
    return ((FLASH->OPTSR_CUR & FLASH_OPTSR_RDP_Msk) >> FLASH_OPTSR_RDP_Pos) != 0xAAU;
    #else
    return ((FLASH->OPTCR & FLASH_OPTCR_RDP_Msk) >> FLASH_OPTCR_RDP_Pos) != 0xAAU;
    #endif
}

bool port_secure_boot(void) {
    return port_secure_closed();
}
#endif
#endif

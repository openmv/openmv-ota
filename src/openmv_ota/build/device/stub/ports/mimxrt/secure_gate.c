/*
 * OpenMV boot stub -- the i.MX RT1062's secure boot gate.
 *
 * Shared by the stub (port.h) and the bootloader's check of the stub (common/boot_verify.c),
 * so the two never disagree on whether a chip is closed: a secure boot key is in the fuses
 * when the hash of the HAB super root keys is (SRK_HASH, fuse words 0x18-0x1F), or HAB is
 * closed (SEC_CONFIG[1], fuse word 6 bit 1). Either one says the owner has started closing
 * the chip.
 *
 * All nine are shadowed: the OCOTP loads them at reset and software reads the shadow. None
 * of them is ever read-locked (the SRK hash is public; HAB itself reads it).
 */
#include "stub.h"
#include "port.h"
#include "port_mimxrt.h"

#if !defined(STUB_SECURE_BOOT_FORCE)

#define SEC_CONFIG_CLOSED   (1U << 1)   // fuse word 6 (CFG5): SEC_CONFIG[1]

bool port_secure_boot(void) {
    CCM->CCGR2 |= CCM_CCGR2_CG6_MASK;   // the fuse controller's clock
    if (OCOTP->CFG5 & SEC_CONFIG_CLOSED) {
        return true;
    }
    const volatile uint32_t *srk[] = {
        &OCOTP->SRK0, &OCOTP->SRK1, &OCOTP->SRK2, &OCOTP->SRK3,
        &OCOTP->SRK4, &OCOTP->SRK5, &OCOTP->SRK6, &OCOTP->SRK7,
    };
    for (uint32_t i = 0; i < 8; i++) {
        if (*srk[i]) {
            return true;
        }
    }
    return false;
}

#endif

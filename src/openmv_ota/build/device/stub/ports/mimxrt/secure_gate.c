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

// HAB's verdict on the bootloader, for the firmware to read: asked of the ROM's HAB API (its
// vector table at 0x00200300, report_status at +0x24) by the bootloader, before the stub copies
// itself over the OCRAM where HAB keeps its state (0x20200000), and left in SRC_GPR7, which
// holds it until the next power-on reset and which nothing else here uses (GPR1-2 are the
// wakeup entry and its argument, the bootloader keeps GPR3). 'H' in the top byte, then HAB's
// status (0xF0 success: no event logged), its configuration (0xF0 open, 0xCC closed) and its
// state (0x99 trusted, 0x66 non-secure ...). On an open chip HAB checks a signed bootloader and
// logs what fails but boots it anyway: a success here, with the SRK hash in the fuses, is what
// proves the fuses, the keys and the signature agree before the chip is closed.
#define HAB_RVT             (0x00200300U)
#define HAB_REPORT_EVENT    (HAB_RVT + 0x20U)
#define HAB_REPORT_STATUS   (HAB_RVT + 0x24U)
#define HAB_STS_ANY         (0x00U)
#define BOOT_NOTE_GPR       (6U)                // SRC->GPR[6] is SRC_GPR7
#define BOOT_EVENT_GPR      (7U)                // SRC->GPR[7] is SRC_GPR8
#define BOOT_NOTE_TAG       (0x48000000U)

typedef uint32_t (*hab_report_status_t)(uint8_t *config, uint8_t *state);
typedef uint32_t (*hab_report_event_t)(uint32_t status, uint32_t index, uint8_t *event, uint32_t *bytes);

// SRC_GPR8 keeps HAB's first logged event, what says why a check failed: its status, reason,
// context and engine bytes (the event record's bytes 4-7), or 0 when HAB logged none.
void port_boot_note(void) {
    uint8_t config = 0, state = 0;
    hab_report_status_t report = (hab_report_status_t) *(volatile uint32_t *) HAB_REPORT_STATUS;
    uint32_t status = report(&config, &state) & 0xFFU;
    SRC->GPR[BOOT_NOTE_GPR] = BOOT_NOTE_TAG | (status << 16) | ((uint32_t) config << 8) | state;
    uint8_t event[64];
    uint32_t bytes = sizeof(event);
    hab_report_event_t events = (hab_report_event_t) *(volatile uint32_t *) HAB_REPORT_EVENT;
    uint32_t first = 0;
    if ((events(HAB_STS_ANY, 0, event, &bytes) & 0xFFU) == 0xF0U && bytes >= 8U) {
        first = ((uint32_t) event[4] << 24) | ((uint32_t) event[5] << 16) |
                ((uint32_t) event[6] << 8) | event[7];
    }
    SRC->GPR[BOOT_EVENT_GPR] = first;
}

// Nothing to reopen: on the RT the debug port is what the JTAG_SMODE fuses say.
void port_debug_open(void) {
}

#if !defined(STUB_SECURE_BOOT_FORCE)

#define SEC_CONFIG_CLOSED   (1U << 1)   // fuse word 6 (CFG5): SEC_CONFIG[1]

bool port_secure_closed(void) {
    CCM->CCGR2 |= CCM_CCGR2_CG6_MASK;   // the fuse controller's clock
    return (OCOTP->CFG5 & SEC_CONFIG_CLOSED) != 0;
}

bool port_secure_boot(void) {
    if (port_secure_closed()) {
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

/*
 * OpenMV boot stub -- the Alif Ensemble's secure boot gate.
 *
 * Shared by the stub (port.h) and the bootloader's check of the stub (common/boot_verify.c). A
 * chip is closed once its Secure Enclave has left the DM life cycle: provisioned (HBK1 burned)
 * and in SE, where the SE runs only a TOC the project's keys sign and debug is closed. Only the
 * SE can say: the life cycle is in its device data (SERVICES_version_data_t.LCS).
 *
 * The bootloader asks it, through the bootloader's own SE services (boot/src/ports/alif/
 * alif_services.c, lib/alif/se_services), and leaves the answer for the stub in the word past
 * the stub's RAM (STUB_BOOT_NOTE_ADDR, in the HP core's DTCM, which a jump keeps). The stub reads
 * the note. On a closed chip the SE runs only a bootloader the project's keys sign, so nothing
 * else runs before the stub to write it; a bootloader that leaves no note (the stock one, which
 * a closed chip does not run) means an open chip. A life cycle the bootloader cannot read
 * counts as closed: on an open chip that only holds it to the project's own signed stub.
 */
#include "stub.h"
#include "port.h"

#define LCS_CM              (0U)            // chip manufacture
#define LCS_DM              (1U)            // device manufacture: not provisioned
#define LCS_UNREAD          (0xFFU)
#define NOTE_TAG            (0x4F4D4C00U)   // 'O' 'M' 'L', then the life cycle
#define DEVICE_DATA_LCS     (136U)          // SERVICES_version_data_t.LCS

static inline bool lcs_open(uint32_t lcs) {
    return lcs == LCS_CM || lcs == LCS_DM;
}

#if defined(STUB_GATE_IN_BOOTLOADER)
// The bootloader's, linked into it with this check. They are up while it serves DFU; by the time
// it jumps it has shut them down (port_deinit()), so there they come up for the question and go
// down after it. The SE is asked once. The handle is MHU 0's channel 0, the one the bootloader
// registers (the library computes it).
extern void alif_services_init(void);
extern void alif_services_deinit(void);
extern uint32_t SERVICES_register_channel(uint32_t mhu_id, uint32_t channel_number);
extern uint32_t SERVICES_system_get_device_data(uint32_t services_handle, void *device_info,
                                                uint32_t *error_code);

static uint32_t se_lcs(bool up) {
    static bool asked;
    static uint32_t lcs;
    if (!asked) {
        static uint32_t data[64];           // SERVICES_version_data_t (140 bytes), with room
        uint32_t error = 0;
        if (!up) {
            alif_services_init();
        }
        uint32_t rc = SERVICES_system_get_device_data(SERVICES_register_channel(0, 0), data, &error);
        if (!up) {
            alif_services_deinit();
        }
        lcs = (rc == 0 && error == 0) ? ((const uint8_t *) data)[DEVICE_DATA_LCS] : LCS_UNREAD;
        asked = true;
    }
    return lcs;
}

// The note for the stub. DTCM is not cached, and the stub runs on this core after the jump.
void port_boot_note(void) {
    *(volatile uint32_t *) STUB_BOOT_NOTE_ADDR = NOTE_TAG | se_lcs(false);
}

#if !defined(STUB_SECURE_BOOT_FORCE)
bool port_secure_boot(void) {
    return !lcs_open(se_lcs(false));
}

bool port_secure_boot_dfu(void) {
    return !lcs_open(se_lcs(true));
}

// Provisioning is the AE3's one step: the SE then enforces signatures and shuts debug at once.
bool port_secure_closed(void) {
    return port_secure_boot();
}
#endif

// The SE life cycle closes debug, and only a certificate the SE checks reopens it, one boot at
// a time: nothing the bootloader can do.
void port_debug_open(void) {
}
#elif !defined(STUB_SECURE_BOOT_FORCE)
bool port_secure_boot(void) {
    uint32_t note = *(volatile uint32_t *) STUB_BOOT_NOTE_ADDR;
    return (note & 0xFFFFFF00U) == NOTE_TAG && !lcs_open(note & 0xFFU);
}

bool port_secure_closed(void) {
    return port_secure_boot();
}
#endif

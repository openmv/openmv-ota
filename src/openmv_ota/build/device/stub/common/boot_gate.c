/*
 * OpenMV bootloader DFU gate -- a board with no boot stub (the OpenMV Cam M4).
 *
 * The N6's, the AE3's and the H7 Plus's bootloaders check the stub before they jump to it
 * (boot_verify.c), and the stub checks everything after it, so their DFU may write anything on a
 * closed chip: nothing unsigned runs. A board with no stub has nothing that checks: its
 * bootloader jumps to whatever firmware DFU wrote. So on a closed chip -- readout protection
 * set, the port's gate (ports/<port>/secure_gate.c) -- this bootloader takes no DFU download and
 * gives out no upload. The camera then changes only through its running firmware (signed app
 * updates over the network) until `flash lockdown --step open` erases it from the ROM's DFU.
 *
 * Linked into the bootloader by `build firmware` (firmware.py: the overlay's board_config.h adds
 * this object to the bootloader's link, and its boot_config.h renames the bootloader's own two
 * callbacks to the omv_ota_tree_* names): TinyUSB's DFU class calls these, and these call the
 * bootloader's only on an open chip.
 */
#include <stdbool.h>
#include <stdint.h>

#include "port.h"

#define DFU_STATUS_ERR_WRITE    (0x03)   // DFU 1.1, bStatus errWRITE: "device is unable to write memory"

// TinyUSB's DFU class (dfu_device.h): ends a download block with a status.
void tud_dfu_finish_flashing(uint8_t status);

// The bootloader's own callbacks, renamed by the overlay's boot_config.h.
void omv_ota_tree_download(uint8_t itf, uint16_t block, uint8_t const *buf, uint16_t size);
uint16_t omv_ota_tree_upload(uint8_t itf, uint16_t block, uint8_t *buf, uint16_t size);

// A download block: on a closed chip, refused before the bootloader sees it (the host's dfu-util
// stops at the first block, with nothing written).
void tud_dfu_download_cb(uint8_t itf, uint16_t block, uint8_t const *buf, uint16_t size) {
    if (port_secure_boot()) {
        tud_dfu_finish_flashing(DFU_STATUS_ERR_WRITE);
        return;
    }
    omv_ota_tree_download(itf, block, buf, size);
}

// An upload block: on a closed chip, a short frame of zeros (port.h) -- the host sees the end of
// an empty partition.
uint16_t tud_dfu_upload_cb(uint8_t itf, uint16_t block, uint8_t *buf, uint16_t size) {
    if (port_secure_boot()) {
        return dfu_upload_refused(buf, size);
    }
    return omv_ota_tree_upload(itf, block, buf, size);
}

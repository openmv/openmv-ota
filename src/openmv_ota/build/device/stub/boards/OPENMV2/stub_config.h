/*
 * OpenMV boot stub tree -- OPENMV2 board configuration.
 *
 * The OpenMV Cam M4 has no boot stub: its bootloader jumps to the firmware, which is installed
 * by nothing but USB. What the stub's sources build for it is the bootloader's DFU gate
 * (common/boot_gate.c: on a closed chip the bootloader neither writes nor reads anything over
 * DFU, since nothing would check what it wrote) and the firmware's device lockdown. Readout
 * protection is the gate (ports/stm32/secure_gate.c).
 *
 * Internal flash, 1 MiB:
 *   BOOTLOADER  0x08000000-0x08008000   the camera's keys in its last 4 KiB (0x08007000)
 *   FFS         0x08008000-0x08010000
 *   FIRMWARE    0x08010000-0x080E0000
 *   ROMFS0      0x080E0000-0x08100000
 */
#ifndef STUB_CONFIG_H
#define STUB_CONFIG_H

// The bootloader gates DFU, and there is no stub for it to check.
#define STUB_BOOT_GATE              (1)

// For the headers the gate shares with the stub, which name a stub's sector: the firmware's
// start here, where no stub is.
#define STUB_FLASH_ORIGIN           0x08010000
#define STUB_FLASH_LENGTH           0x4000
#define STUB_INSTALL_START          0x08010000

#ifndef LINKER_SCRIPT
#include "port_stm32.h"
#endif

#endif // STUB_CONFIG_H

/*
 * OpenMV boot stub -- OPENMV_RT1060 (i.MX RT1062) layout.
 *
 * One 16 MiB QSPI NOR part on FlexSPI, memory-mapped at 0x60000000 and booted by the chip's
 * ROM through the FCB at its start. The ROM runs NXP's MCU bootloader from 0x60001000 (the
 * "SBL" the OTA tool provisions), and that jumps to the vector table at 0x60042000: the
 * FLASH_ISR slot of a firmware image laid out from 0x60040000 (FCB, IVT, vectors, text).
 * The stub takes that image's place -- 0x60040000..0x6004FFFF, its head at +0x2000 where the
 * bootloader looks, the 8 KiB before it blank -- and the firmware moves up to 0x60050000 with
 * the same internal layout (its vectors at 0x60052000). The slots are on the same part.
 */
#ifndef STUB_CONFIG_H
#define STUB_CONFIG_H

// Where the stub is linked and the RAM it copies itself into. OCRAM2 (0x20200000, 512 KiB)
// is a fixed bank; the FlexRAM banks (ITCM/DTCM/OCRAM at 0x20280000) are whatever the
// bootloader left and the firmware repartitions them at its own reset, so the stub stays out.
#define STUB_FLASH_ORIGIN           0x60040000
#define STUB_FLASH_LENGTH           0x10000
#define STUB_FLASH_HEAD_OFFSET      0x2000          // the bootloader's jump target, in the region
// The bootloader is OpenMV's build of NXP's flashloader: it asks common/boot_verify.c's two
// hooks before it jumps here and before each host command (boot_verify, STUB_BOOT_SBL).
#define STUB_BOOT_SBL               1
// Where the host puts the FlexSPI option word the bootloader configures the flash from, when
// the ROM's serial download runs it (boards.json's blhost cfg_addr): ITCM, which it does not use.
#define STUB_SBL_CONFIG_ADDR        0x2000
// The lock floor and the stub pin (common/lockfloor.h). The RT1062 keeps its keys in its secure
// element and has no key area, so they have a sector of its own: the last of the bootloader's 256 KiB,
// before the stub. The ROM loads and authenticates only the SBL's boot image (its boot data:
// 48 KiB from the flash's start), the host erases only what it writes (the FCB's sector, the
// SBL's own size, the stub and firmware from STUB_FLASH_ORIGIN), and a closed chip's bootloader
// refuses any erase or write of this sector (boot_verify.c), so only the stub writes it. Nor
// does it take a write of the FCB, whose lookup table the stub erases and programs with: the
// bootloader writes that block itself, from an option word.
#define STUB_LOCK_FLOOR_ADDR        0x6003F000
#define STUB_CODE_ORIGIN            0x20200000      // OCRAM2: code
#define STUB_CODE_LENGTH            0x10000
#define STUB_RAM_ORIGIN             0x20210000      // OCRAM2: stack, data, bss
#define STUB_RAM_LENGTH             0x10000
#define STUB_BUF_ORIGIN             0x20220000      // OCRAM2: decoder + flash buffers
#define STUB_BUF_LENGTH             0x60000
#define STUB_STACK_SIZE             0x4000

// The flash, in the memory-mapped (FlexSPI AHB) view.
#define STUB_XIP_BASE               0x60000000
#define STUB_FLASH_SIZE             0x01000000
#define STUB_FLASH_BLOCK            0x1000          // erase sector
#define STUB_FLASH_PAGE             0x100           // program page
#define STUB_INSTALL_START          0x60050000      // dest window
#define STUB_INSTALL_END            0x603FF000
#define STUB_RECORD_ADDR            0x603FF000      // the install record's sector
#define STUB_CRYPT_START            STUB_INSTALL_START  // ciphertext at rest: the install window,
#define STUB_CRYPT_END              STUB_INSTALL_END    //   and not the record after it (bee.c)
#define STUB_SLOT_CRYPT             1               // and the booted slot's body (verify.c, install.c)
#define STUB_CRYPT_GRAIN            0x1000          // a ciphered range ends on a 4 KiB boundary
#define STUB_FIRMWARE_ADDR          (STUB_INSTALL_START + 0x2000)   // the firmware's FLASH_ISR
#define STUB_ROMFS_ORIGIN           0x60800000
#define STUB_ROMFS_LENGTH           0x00800000
#define STUB_CONTROL_STRIDE         16

// Where firmware may put its stack (the vector-table plausibility check): ITCM, DTCM, OCRAM.
#define STUB_RAM_START              0x00001000
#define STUB_RAM_END                0x20300000

#define STUB_FLEXSPI_INSTANCE       (0)
#define STUB_UART_CLOCK             (24000000)      // the oscillator, selected by port_uart_init
#define STUB_LED_PIN                (0)             // index in stub_pins
#define STUB_WDT_WDOG1_ID           (0)             // machine.WDT(0) is WDOG1

#ifndef LINKER_SCRIPT
#include "port_mimxrt.h"

static const stub_pin_t stub_pins[] = {
    { .gpio = GPIO2, .pin = 10, .mux = kIOMUXC_SW_MUX_CTL_PAD_GPIO_B0_10, .alt = 5 },   // LED1 (active low)
};
#define STUB_PINS_COUNT             (sizeof(stub_pins) / sizeof(stub_pins[0]))

// Debug UARTs by the firmware's machine.UART id (TX only): 1 = LPUART1 on P4, 0 = LPUART3.
static const stub_uart_t stub_uarts[] = {
    { .id = 1, .uart = LPUART1, .mux = kIOMUXC_SW_MUX_CTL_PAD_GPIO_AD_B0_12, .alt = 2,
      .ccgr = &CCM->CCGR5, .ccgr_mask = CCM_CCGR5_CG12_MASK },
    { .id = 0, .uart = LPUART3, .mux = kIOMUXC_SW_MUX_CTL_PAD_GPIO_B0_08, .alt = 2,
      .ccgr = &CCM->CCGR0, .ccgr_mask = CCM_CCGR0_CG6_MASK },
};
#define STUB_UARTS_COUNT            (sizeof(stub_uarts) / sizeof(stub_uarts[0]))
#endif // LINKER_SCRIPT

#endif // STUB_CONFIG_H

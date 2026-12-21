/*
 * OpenMV boot stub -- STM32 port.
 *
 * The stub inherits the bootloader's clock tree and leaves it alone, exactly as the
 * firmware does when the bootloader jumps to it. It owns only the flash, the LED, the
 * debug UART and the watchdog.
 *
 * Two flash models share this file. The N6 (STM32N6) runs from and installs into one
 * external octal flash through the bootloader's XSPI driver (xspi.c): reads come off the
 * memory map until an install switches the controller to indirect mode. The H7 boards
 * (STM32H7: the OpenMV Cam H7 Plus / Pure Thermal and the Arduino Portenta, Giga and
 * Nicla Vision) install into the internal flash, programmed a 32-byte flash word at a
 * time, and keep their slots on a QSPI part read in indirect mode (qspi.c) -- there is
 * no memory map to restore, only a controller to leave reset.
 */
#include <string.h>
#include STM32_HAL_H
#include "stub.h"
#include "port.h"
#include "port_stm32.h"
#if defined(STM32N6)
#include "board_config.h"               // the firmware's board: oscillators, PLLs, ICs
#endif
#if defined(STM32H7) && defined(STUB_SLOT_CRYPT)
#include "flash_key.h"
#include "mce_stream.h"
#endif

#if defined(IWDG1) && !defined(IWDG)
#define IWDG IWDG1
#endif

uint32_t SystemCoreClock = HSI_VALUE;
#if defined(STM32H7)
uint32_t SystemD2Clock = HSI_VALUE;     // the HAL's RCC code keeps both of these current
const uint8_t D1CorePrescTable[16] = { 0, 0, 0, 0, 1, 2, 3, 4, 1, 2, 3, 4, 6, 7, 8, 9 };
#endif

static bool prog_mode = false;

void SystemCoreClockUpdate(void) {
    #if defined(STM32N6)
    SystemCoreClock = HAL_RCC_GetCpuClockFreq();
    #else
    SystemCoreClock = HAL_RCC_GetSysClockFreq() >>
                      (D1CorePrescTable[(RCC->D1CFGR & RCC_D1CFGR_D1CPRE) >> RCC_D1CFGR_D1CPRE_Pos] & 0x1FU);
    #endif
}

#if defined(STM32H7)
// The MPU table as the bootloader left it, restored at the jump (see port_init).
#define MPU_SAVED_MAX           (16)
static uint32_t mpu_saved[MPU_SAVED_MAX][2];
static uint32_t mpu_regions;
#endif

// Called by start.s from the flash-resident head, before the image is copied to SRAM:
// undo what the bootloader left on that would make that copy incoherent. The OpenMV
// bootloader hands over with the caches off; MCUboot on the Arduino boards does not
// promise that, and a copy made through a live D-cache is not what the I-cache then
// fetches. Registers only: nothing of ours is in RAM yet.
__attribute__((section(".flash_head.prep"), used, noinline))
void stub_head_prep(void) {
    #if defined(STM32H7)
    ARM_MPU_Disable();
    if (SCB->CCR & SCB_CCR_DC_Msk) {
        SCB_DisableDCache();            // cleans and invalidates on the way out
    }
    if (SCB->CCR & SCB_CCR_IC_Msk) {
        SCB_DisableICache();
    }
    #endif
}

void SysTick_Handler(void) {
    HAL_IncTick();
}

#define GPIO_CLOCK(port) \
    if (gpio == GPIO##port) { __HAL_RCC_GPIO##port##_CLK_ENABLE(); }

static void gpio_clock(GPIO_TypeDef *gpio) {
    GPIO_CLOCK(A)
    GPIO_CLOCK(B)
    GPIO_CLOCK(C)
    GPIO_CLOCK(D)
    GPIO_CLOCK(E)
    GPIO_CLOCK(F)
    GPIO_CLOCK(G)
    GPIO_CLOCK(H)
    #ifdef GPIOI
    GPIO_CLOCK(I)
    #endif
    #ifdef GPIOJ
    GPIO_CLOCK(J)
    #endif
    #ifdef GPIOK
    GPIO_CLOCK(K)
    #endif
    #ifdef GPION
    GPIO_CLOCK(N)
    #endif
    #ifdef GPIOO
    GPIO_CLOCK(O)
    #endif
    #ifdef GPIOP
    GPIO_CLOCK(P)
    #endif
    #ifdef GPIOQ
    GPIO_CLOCK(Q)
    #endif
}

#if defined(STUB_PARK_CM4) && defined(FLASH_OPTSR_BCM4)
// An STM32H747 option bit, BCM4, boots the Cortex-M4 at every reset from the start of flash
// bank 2 (its BOOT_CM4 address, 0x08100000): the middle of the firmware the stub installs. An
// Arduino Giga leaves the factory with it set (OPTSR 0x0bc6aaf0, read off the bench Giga; the
// Portenta and the Nicla Vision, 0x0b86aaf0). The M4 then ran whatever firmware bytes sat there
// while the stub rewrote them: every update that changed the firmware failed to install
// (CAUSE_INSTALL) and the old firmware was reinstalled, boot after boot. Nothing OpenMV runs uses
// the M4. So the stub clears that one bit -- at readout protection level 0, with no option change
// pending, nothing else written -- and resets at once: this boot's M4 is already running, and
// the next boot, and every one after it, starts without it. Once per board.
static void park_cm4(void) {
    uint32_t cur = FLASH->OPTSR_CUR;
    if (!(cur & FLASH_OPTSR_BCM4) || (cur & FLASH_OPTSR_OPT_BUSY)
        || ((cur & FLASH_OPTSR_RDP_Msk) >> FLASH_OPTSR_RDP_Pos) != 0xAAU
        || FLASH->OPTSR_PRG != cur) {
        return;
    }
    if (HAL_FLASH_OB_Unlock() != HAL_OK) {
        return;
    }
    FLASH->OPTSR_PRG = cur & ~FLASH_OPTSR_BCM4;
    HAL_StatusTypeDef ok = HAL_FLASH_OB_Launch();
    HAL_FLASH_OB_Lock();
    if (ok == HAL_OK && !(FLASH->OPTSR_CUR & FLASH_OPTSR_BCM4)) {
        NVIC_SystemReset();
    }
}
#endif

int port_init(void) {
    // The bootloader left the caches off; make sure nothing stale survives the copy.
    if (SCB->CCR & SCB_CCR_IC_Msk) {
        SCB_InvalidateICache();
    }
    if (SCB->CCR & SCB_CCR_DC_Msk) {
        SCB_CleanInvalidateDCache();
    }
    // Invalidate the data cache ourselves, before anything else runs with it off. CMSIS's
    // SCB_EnableDCache invalidates too, but on the H7 Plus that was not enough: one boot in
    // three -- after a debug-core reset of the running firmware, or the boot that installs --
    // the jump's final clean wrote a line back to an address nothing in the stub ever wrote
    // (ABFSR: AXIM slave error, no address; SDRAM range once), an IMPRECISERR the stub skips.
    // With this invalidate first: 0 faults in 19 boots (5 installs) against 6 of 8 installs
    // before. The cache RAM keeps whatever it held, and a line that is wrongly valid and dirty
    // is a write to a random address the first time anything cleans.
    SCB_InvalidateDCache();
    __DSB();
    __ISB();

    SystemCoreClockUpdate();
    HAL_Init();
    HAL_NVIC_SetPriority(SysTick_IRQn, 0, 0);
    #if defined(STUB_PARK_CM4) && defined(FLASH_OPTSR_BCM4)
    park_cm4();                                 // first: before the M4 can disturb an install
    #endif
    #if defined(STM32H7)
    SCB->SHCSR |= SCB_SHCSR_BUSFAULTENA_Msk;    // a bad flash read is a BusFault, not a HardFault
    #endif

    for (size_t i = 0; i < STUB_PINS_COUNT; i++) {
        const stub_pin_t *pin = &stub_pins[i];
        GPIO_InitTypeDef cfg = {
            .Pin = pin->pin,
            .Pull = pin->pull,
            .Speed = pin->speed,
            .Mode = pin->mode,
            .Alternate = pin->alt,
        };
        gpio_clock(pin->gpio);
        HAL_GPIO_Init(pin->gpio, &cfg);
    }
    #if defined(STM32H7)
    // 1-line SPI never drives IO2/IO3, which the part reads as WP# and HOLD# (or RESET#) while
    // its QE bit is clear. Hold both high for as long as the stub owns the bus, rather than
    // leave them to float; port_jump() hands the pins back as inputs.
    for (size_t i = STUB_QSPI_PIN_START + 4; i < STUB_QSPI_PIN_START + STUB_QSPI_PIN_COUNT; i++) {
        const stub_pin_t *pin = &stub_pins[i];
        GPIO_InitTypeDef cfg = {
            .Pin = pin->pin,
            .Pull = GPIO_PULLUP,
            .Speed = pin->speed,
            .Mode = GPIO_MODE_OUTPUT_PP,
        };
        HAL_GPIO_WritePin(pin->gpio, pin->pin, GPIO_PIN_SET);
        HAL_GPIO_Init(pin->gpio, &cfg);
    }
    #endif
    port_led(false);

    #if defined(STM32H7)
    // The QSPI part is only ever driven in indirect mode here, and in the default memory map
    // its 256 MiB window at STUB_QSPI_BASE is Normal memory: the Cortex-M7 may load from any
    // such address it has in flight, down a branch it then does not take. One speculative
    // read into the window while the controller is in indirect mode wedges its state
    // machine -- BUSY forever, every command times out, no re-init helps -- which is how the
    // Portenta lost about one boot in seven at a hard reset (the first reset instruction never
    // completed, with the whole clock tree textbook). The firmware's driver guards the window
    // with a no-access MPU region whenever it leaves memory-mapped mode; the stub does the
    // same for its whole life, over the default map for everything else. port_jump puts the
    // table back and leaves the MPU off, as it was found.
    //
    // The table is not empty on arrival: the Arduino bootloader is an mbed application, and
    // mbed leaves its regions behind, among them one that makes all of SRAM execute-never.
    // Disabling the MPU (stub_head_prep) only sleeps them; the first enable, with any
    // configuration at all, woke that region under the stub's own code in AXI SRAM and
    // parked the board in HardFault (IACCVIOL on the fetch right after the enable; bench,
    // 2026-11-02). So every region is saved and switched off before ours goes in.
    ARM_MPU_Disable();
    mpu_regions = (MPU->TYPE & MPU_TYPE_DREGION_Msk) >> MPU_TYPE_DREGION_Pos;
    if (mpu_regions > MPU_SAVED_MAX) {
        mpu_regions = MPU_SAVED_MAX;
    }
    for (uint32_t i = 0; i < mpu_regions; i++) {
        MPU->RNR = i;
        mpu_saved[i][0] = MPU->RBAR;
        mpu_saved[i][1] = MPU->RASR;
        MPU->RASR = 0;
        MPU->RBAR = 0;
    }
    ARM_MPU_SetRegion(ARM_MPU_RBAR(0, STUB_QSPI_BASE),
                      ARM_MPU_RASR(1, ARM_MPU_AP_NONE, 0, 0, 0, 0, 0, ARM_MPU_REGION_SIZE_256MB));
    ARM_MPU_Enable(MPU_CTRL_PRIVDEFENA_Msk);
    #endif

    SCB_EnableICache();
    #ifndef STUB_DCACHE_OFF
    SCB_EnableDCache();
    #endif
    return 0;
}

void port_cache_clean(const void *p, uint32_t n) {
    if (SCB->CCR & SCB_CCR_DC_Msk) {
        SCB_CleanDCache_by_Addr((void *) ((uintptr_t) p & ~31U), n + ((uintptr_t) p & 31U));
    }
}

uint32_t port_ticks_ms(void) {
    return HAL_GetTick();
}

// Let the debug UART finish what it holds before the core sleeps. The STM32N6 gates a
// peripheral's clock while the core is in Sleep unless told otherwise, so a WFI with a
// character still in the transmitter freezes it mid-frame and lets it out a tick at a time:
// the end of one log line and the start of the next arrived as garbage on every flash
// controller init ("stub: xspi kclk 0x0bebc200" then 7 junk bytes where "\r\nstub:" belonged).
static void uart_drain(void);

void port_delay_ms(uint32_t ms) {
    uint32_t start = HAL_GetTick();
    uart_drain();
    while ((HAL_GetTick() - start) < ms) {
        __WFI();
    }
}

void port_pin_write(uint32_t index, uint32_t state) {
    const stub_pin_t *p = &stub_pins[index];
    HAL_GPIO_WritePin(p->gpio, p->pin, state ? GPIO_PIN_SET : GPIO_PIN_RESET);
}

void port_led(bool on) {
    port_pin_write(STUB_LED_PIN, !on);      // active low
}

void port_led_blink(uint32_t interval_ms) {
    static uint32_t start_ms = 0;
    static bool state = false;
    if ((HAL_GetTick() - start_ms) < interval_ms) {
        return;
    }
    state = !state;
    port_led(state);
    start_ms = HAL_GetTick();
}

// ---- Flash ------------------------------------------------------------------

#if defined(STM32N6)

// Inside the XSPI part, without wrapping. The part ignores the address bits above its size,
// so an offset past its end lands at its start, on the bootloader.
static bool in_xip(uint32_t addr, uint32_t size) {
    return addr >= STUB_XIP_BASE && addr - STUB_XIP_BASE <= OMV_BOOT_XSPI_FLASH_SIZE &&
           size <= OMV_BOOT_XSPI_FLASH_SIZE - (addr - STUB_XIP_BASE);
}

int port_flash_read(uint32_t addr, uint8_t *buf, uint32_t size) {
    if (!in_xip(addr, size)) {
        return -1;
    }
    if (!prog_mode) {
        memcpy(buf, (const void *) addr, size);     // through the cipher engine, where it is on
        return 0;
    }
    int ret = spi_flash_read(addr - STUB_XIP_BASE, buf, size);
    #ifdef STUB_CRYPT_START
    if (ret == 0) {
        mce_xor(addr, buf, size);                   // indirect mode reads what is stored
    }
    #endif
    return ret;
}

#ifdef STUB_CRYPT_START
static uint8_t crypt_chunk[4096] STUB_BUFFER_SMALL;

int port_crypt_init(void) {
    return mce_init();
}

// A range just changed under the caches, and under the controller's read-ahead: a read
// somewhere else makes the next one in the range start afresh.
static void crypt_changed(void) {
    SCB_CleanInvalidateDCache();
    SCB_InvalidateICache();
    if (!prog_mode) {
        (void) *(volatile const uint32_t *) STUB_FLASH_ORIGIN;
    }
}

int port_crypt_select(const uint8_t *tweak) {
    int ret = mce_select(tweak);
    crypt_changed();
    return ret;
}

int port_crypt_slot_select(const uint8_t *tweak, uint32_t start, uint32_t end) {
    int ret = mce_slot_select(tweak, start, end);
    crypt_changed();
    return ret;
}

void port_crypt_lock(void) {
    mce_lock();
}

int port_flash_read_stored(uint32_t addr, uint8_t *buf, uint32_t size) {
    if (!prog_mode || !in_xip(addr, size)) {
        return -1;
    }
    return spi_flash_read(addr - STUB_XIP_BASE, buf, size);
}
#endif

int port_flash_prog_begin(void) {
    if (prog_mode) {
        return 0;
    }
    int ret;
    if (!spi_flash_initialized()) {
        // First time: out of the bootloader's memory map and into a known flash state --
        // the driver resets the controller and hardware-resets the part (-> 1-line SPI).
        // The bootloader's map is gone from here on, so a transient failure is tried again:
        // there is nothing to fall back to that could still be read.
        ret = -1;
        for (int i = 0; i < 3 && ret != 0; i++) {
            spi_flash_deinit();
            ret = xspi_flash_init();
            log_kv("xspi init", ret);
        }
    } else {
        // Our own memory map: leave it the way the firmware's driver does, in place.
        ret = spi_flash_memory_unmap();
        log_kv("xspi unmap", ret);
    }
    if (ret != 0) {
        return -1;
    }
    prog_mode = true;
    return 0;
}

int port_flash_prog_end(void) {
    if (!prog_mode) {
        return 0;
    }
    // A failed map puts the part back in SPI mode (xspi.c), so it is tried again: the
    // firmware the stub jumps to runs from the map.
    int ret = -1;
    for (int i = 0; i < 3 && ret != 0; i++) {
        ret = spi_flash_memory_map(true);
        if (ret != 0) {
            log_kv("xspi map", ret);
        }
    }
    if (ret != 0) {
        return -1;
    }
    prog_mode = false;
    // The memory map changed under the cache.
    SCB_CleanInvalidateDCache();
    return 0;
}

int port_flash_erase(uint32_t addr) {
    if (!prog_mode || (addr % STUB_FLASH_BLOCK) != 0 || !in_xip(addr, STUB_FLASH_BLOCK)) {
        return -1;
    }
    return spi_flash_erase_block(addr - STUB_XIP_BASE);
}

int port_flash_write(uint32_t addr, const uint8_t *buf, uint32_t size) {
    if (!prog_mode || (addr % 16) != 0 || (size % 16) != 0 || !in_xip(addr, size)) {
        return -1;
    }
    #ifdef STUB_CRYPT_START
    if (mce_covers(addr, size)) {
        // What is stored there is ciphertext: encrypt a copy, a chunk at a time.
        while (size) {
            uint32_t n = (size < sizeof(crypt_chunk)) ? size : sizeof(crypt_chunk);
            memcpy(crypt_chunk, buf, n);
            mce_xor(addr, crypt_chunk, n);
            if (spi_flash_write(addr - STUB_XIP_BASE, crypt_chunk, n) != 0) {
                return -1;
            }
            addr += n;
            buf += n;
            size -= n;
        }
        return 0;
    }
    #endif
    return spi_flash_write(addr - STUB_XIP_BASE, buf, size);
}

#elif defined(STM32H7)

// Internal flash: two banks of eight 128 KiB sectors, programmed in 32-byte flash words,
// read through the bus. The slots live on the QSPI part (qspi.c), by chip offset.
#define AXI_FLASH_BASE          (0x08000000U)
#define AXI_FLASH_SIZE          (0x200000U)

static volatile uint32_t flash_faults = 0;
static volatile uint32_t fault_cfsr = 0;        // the last fault's CFSR / BFAR, for the jump-step log:
static volatile uint32_t fault_bfar = 0;        //   BFARVALID set = a precise fault with an address
static volatile uint32_t fault_abfsr = 0;       // M7 auxiliary BFSR: which bus (ITCM/DTCM/AHBP/AXIM/EPPB) and type
static volatile bool flash_reading = false;     // inside port_flash_read's copy: a fault is a torn word
static volatile bool jumping = false;           // in port_jump: everything is verified, a stray fault
                                                //   must not stop the boot (seen on the H7 Plus)

static bool in_axi_flash(uint32_t addr, uint32_t size) {
    return addr >= AXI_FLASH_BASE && addr - AXI_FLASH_BASE <= AXI_FLASH_SIZE &&
           size <= AXI_FLASH_SIZE - (addr - AXI_FLASH_BASE);
}

static bool in_qspi(uint32_t addr, uint32_t size) {
    return addr >= STUB_QSPI_BASE && addr - STUB_QSPI_BASE <= STUB_QSPI_FLASH_SIZE &&
           size <= STUB_QSPI_FLASH_SIZE - (addr - STUB_QSPI_BASE);
}

// A flash word whose programming was cut short reads back as a double ECC error: the
// H7 raises an NMI (and a BusFault if the bus returns the error), the handlers below
// count it, and the read that tripped it fails -- "corrupt", so the stub installs again.
// Only a fault inside port_flash_read's copy is read that way; any other fault is a bug
// in the stub and parks the board (the LED cannot blink from a handler), never resumes.
void NMI_Handler(void) {
    if (FLASH->SR1 & FLASH_SR_DBECCERR) {
        FLASH->CCR1 = FLASH_CCR_CLR_DBECCERR;
    }
    if (FLASH->SR2 & FLASH_SR_DBECCERR) {
        FLASH->CCR2 = FLASH_CCR_CLR_DBECCERR;
    }
    flash_faults++;
    while (!flash_reading && !jumping) {
    }
}

// Step over the faulting instruction (16- or 32-bit Thumb) and resume; the load's
// destination holds garbage the caller discards once it sees the fault count move.
void stub_fault_skip(uint32_t *frame) {
    while (!flash_reading && !jumping) {
    }
    uint32_t pc = frame[6];
    uint16_t op = *(const uint16_t *) pc;
    frame[6] = pc + (((op & 0xF800U) >= 0xE800U) ? 4 : 2);
    fault_cfsr = SCB->CFSR;
    fault_bfar = SCB->BFAR;
    fault_abfsr = SCB->ABFSR;
    SCB->ABFSR = SCB->ABFSR;
    SCB->CFSR = SCB->CFSR;
    SCB->HFSR = SCB->HFSR;
    flash_faults++;
}

__attribute__((naked)) void BusFault_Handler(void) {
    __asm volatile ("mrs r0, msp\n\tb stub_fault_skip");
}

__attribute__((naked)) void HardFault_Handler(void) {
    __asm volatile ("mrs r0, msp\n\tb stub_fault_skip");
}

#ifdef STUB_SLOT_CRYPT
// The slots are ciphertext at rest, and this chip has no engine to decipher them: the
// firmware reads the booted slot into RAM through the same cipher (its flash_crypt
// module), and the stub runs it here, both ways, over the one range a slot is selected on
// -- the body of the slot being verified, booted or written. The cipher is the N6 engine's
// stream in software (mce_stream.c: AES-128 in counter mode over the flash address, under
// the slot's tweak), and the key is the camera's own, made by the firmware on its first
// boot and kept in the key area in internal flash (flash_key.h). Everything else on the
// part (the other slot, every slot's status sector and trailer, /flash) is read and
// written as it is stored.
static bool crypt_keyed = false;
static uint8_t crypt_flash_key[16];
static mce_stream_t crypt_stream;
static uint32_t crypt_start = 0, crypt_end = 0;             // [start, end): empty when equal
static uint8_t crypt_chunk[256] __attribute__((aligned(4)));

static int key_area_read(uint32_t off, uint8_t *dst, uint32_t len) {
    return port_flash_read(STUB_KEY_AREA + off, dst, len);
}

int port_crypt_init(void) {
    // A camera that has not made its key yet (its first boot) is not an error: its slots
    // run as flashed until it has. The key area is internal flash: a word a power cut tore
    // reads as a fault, which costs only the place it is in (flash_key_load).
    crypt_keyed = flash_key_load(key_area_read, crypt_flash_key);
    return 0;
}

bool port_crypt_keyed(void) {
    return crypt_keyed;
}

int port_crypt_slot_select(const uint8_t *tweak, uint32_t start, uint32_t end) {
    crypt_start = crypt_end = 0;
    if (tweak == NULL) {
        return 0;
    }
    if (!crypt_keyed || end < start || !in_qspi(start, end - start)) {
        return -1;
    }
    mce_stream_init(&crypt_stream, crypt_flash_key, tweak);
    crypt_start = start;
    crypt_end = end;
    return 0;
}

// Nothing of the key stays in RAM for the firmware to find: it reads its own copy.
void port_crypt_lock(void) {
    memset(crypt_flash_key, 0, sizeof(crypt_flash_key));
    memset(&crypt_stream, 0, sizeof(crypt_stream));
    crypt_start = crypt_end = 0;
}

// How much of [addr, addr + size) lies on one side of the ciphered range's edges, and
// whether that piece is inside it.
static uint32_t crypt_piece(uint32_t addr, uint32_t size, bool *inside) {
    *inside = addr >= crypt_start && addr < crypt_end;
    uint32_t room = size;
    if (*inside) {
        room = crypt_end - addr;
    } else if (addr < crypt_start) {
        room = crypt_start - addr;
    }
    return (room < size) ? room : size;
}

int port_flash_read_stored(uint32_t addr, uint8_t *buf, uint32_t size) {
    if (in_qspi(addr, size)) {
        return qspi_flash_read(addr - STUB_QSPI_BASE, buf, size);
    }
    return port_flash_read(addr, buf, size);
}
#endif

int port_flash_read(uint32_t addr, uint8_t *buf, uint32_t size) {
    if (in_axi_flash(addr, size)) {
        uint32_t before = flash_faults;
        flash_reading = true;
        memcpy(buf, (const void *) addr, size);
        __DSB();
        flash_reading = false;
        return (flash_faults == before) ? 0 : -1;
    }
    if (in_qspi(addr, size)) {
        if (qspi_flash_read(addr - STUB_QSPI_BASE, buf, size) != 0) {
            return -1;
        }
        #ifdef STUB_SLOT_CRYPT
        while (size) {
            bool inside;
            uint32_t n = crypt_piece(addr, size, &inside);
            if (inside) {
                mce_stream_xor(&crypt_stream, addr, buf, n);
            }
            addr += n;
            buf += n;
            size -= n;
        }
        #endif
        return 0;
    }
    return -1;
}

int port_flash_prog_begin(void) {
    if (prog_mode) {
        return 0;
    }
    HAL_FLASH_Unlock();
    __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_ALL_ERRORS_BANK1 | FLASH_FLAG_ALL_ERRORS_BANK2);
    prog_mode = true;
    return 0;
}

int port_flash_prog_end(void) {
    if (!prog_mode) {
        return 0;
    }
    HAL_FLASH_Lock();
    prog_mode = false;
    return 0;
}

int port_flash_erase(uint32_t addr) {
    #ifdef STUB_SLOT_CRYPT
    // A slot's block on the QSPI part: one of its 4 KiB sectors (STUB_SLOT_BLOCK).
    if (prog_mode && (addr % STUB_SLOT_BLOCK) == 0 && in_qspi(addr, STUB_SLOT_BLOCK)) {
        return qspi_flash_erase(addr - STUB_QSPI_BASE);
    }
    #endif
    if (!prog_mode || (addr % STUB_FLASH_BLOCK) != 0 || !in_axi_flash(addr, STUB_FLASH_BLOCK)) {
        return -1;
    }
    uint32_t sector = (addr - AXI_FLASH_BASE) / FLASH_SECTOR_SIZE;
    FLASH_EraseInitTypeDef erase = {
        .TypeErase = FLASH_TYPEERASE_SECTORS,
        .Banks = (sector < FLASH_SECTOR_TOTAL) ? FLASH_BANK_1 : FLASH_BANK_2,
        .Sector = sector % FLASH_SECTOR_TOTAL,
        .NbSectors = 1,
        .VoltageRange = FLASH_VOLTAGE_RANGE_3,
    };
    uint32_t error = 0;
    __HAL_FLASH_CLEAR_FLAG(FLASH_FLAG_ALL_ERRORS_BANK1 | FLASH_FLAG_ALL_ERRORS_BANK2);
    return (HAL_FLASHEx_Erase(&erase, &error) == HAL_OK) ? 0 : -1;
}

int port_flash_write(uint32_t addr, const uint8_t *buf, uint32_t size) {
    if (!prog_mode) {
        return -1;
    }
    if (in_axi_flash(addr, size)) {
        if ((addr % STUB_WRITE_UNIT) != 0 || (size % STUB_WRITE_UNIT) != 0 || ((uintptr_t) buf % 4) != 0) {
            return -1;
        }
        for (uint32_t i = 0; i < size; i += STUB_WRITE_UNIT) {
            if (HAL_FLASH_Program(FLASH_TYPEPROGRAM_FLASHWORD, addr + i, (uint32_t) (buf + i)) != HAL_OK) {
                return -1;
            }
        }
        return 0;
    }
    if (in_qspi(addr, size)) {
        #ifdef STUB_SLOT_CRYPT
        while (size) {
            bool inside;
            uint32_t n = crypt_piece(addr, size, &inside);
            if (inside) {
                // What is stored there is ciphertext: a copy of the bytes, ciphered, is
                // what reaches the part.
                if (n > sizeof(crypt_chunk)) {
                    n = sizeof(crypt_chunk);
                }
                memcpy(crypt_chunk, buf, n);
                mce_stream_xor(&crypt_stream, addr, crypt_chunk, n);
            }
            if (qspi_flash_write(addr - STUB_QSPI_BASE, inside ? crypt_chunk : buf, n) != 0) {
                return -1;
            }
            addr += n;
            buf += n;
            size -= n;
        }
        return 0;
        #else
        return qspi_flash_write(addr - STUB_QSPI_BASE, buf, size);
        #endif
    }
    return -1;
}

#endif

// ---- Debug UART (TX only, polled) --------------------------------------------
//
// Registers, not HAL_UART_Init: that waits on TEACK with a ~9 hour timeout. The stub
// must never park on its debug output, so every wait here is bounded by the tick.

static USART_TypeDef *uart_inst = NULL;

// Bus clock on; returns the RCC_PERIPHCLK id the HAL reports the kernel clock under.
#define UART_CLOCK(inst, name, periph) \
    if (uart == inst) { \
        __HAL_RCC_##name##_CLK_ENABLE(); \
        return periph; \
    }

static uint64_t uart_bus_clock(USART_TypeDef *uart) {
    #ifdef USART1
    UART_CLOCK(USART1, USART1, RCC_PERIPHCLK_USART1)
    #endif
    #ifdef USART2
    UART_CLOCK(USART2, USART2, RCC_PERIPHCLK_USART2)
    #endif
    #ifdef USART3
    UART_CLOCK(USART3, USART3, RCC_PERIPHCLK_USART3)
    #endif
    #ifdef UART4
    UART_CLOCK(UART4, UART4, RCC_PERIPHCLK_UART4)
    #endif
    #ifdef UART5
    UART_CLOCK(UART5, UART5, RCC_PERIPHCLK_UART5)
    #endif
    #ifdef USART6
    UART_CLOCK(USART6, USART6, RCC_PERIPHCLK_USART6)
    #endif
    #ifdef UART7
    UART_CLOCK(UART7, UART7, RCC_PERIPHCLK_UART7)
    #endif
    #ifdef UART8
    UART_CLOCK(UART8, UART8, RCC_PERIPHCLK_UART8)
    #endif
    return 0;
}

// The clock tree the UART needs, set up the way the firmware sets it up -- from the
// same board macros (board_config.h in the firmware's board directory), so the stub
// follows the board. On the N6 that is the oscillators and PLL3/PLL4 the board names
// (HAL_RCC_OscConfig in system_stm32n6.c) and IC14 from PLL1; then every UART runs
// from IC14 (uart_init0). The bootloader leaves PLL3 off, and with it off the USART
// kernel-clock mux never delivers a clock, whichever source is selected: TEACK never
// rises and the first byte sits in TDR until the firmware turns PLL3 on. PLL1 is left
// alone, like the firmware does: the CPU is running from it.
static void uart_clock_init(void) {
    static bool done = false;
    if (done) {
        return;
    }
    done = true;
    #if defined(STM32N6)
    RCC_OscInitTypeDef osc = {0};
    osc.PLL1.PLLState = RCC_PLL_NONE;
    osc.PLL2.PLLState = RCC_PLL_NONE;
    osc.PLL3.PLLState = RCC_PLL_NONE;
    osc.PLL4.PLLState = RCC_PLL_NONE;
    #if defined(OMV_OSC_PLL3SOURCE)
    osc.PLL3.PLLState = RCC_PLL_ON;
    osc.PLL3.PLLSource = OMV_OSC_PLL3SOURCE;
    osc.PLL3.PLLM = OMV_OSC_PLL3M;
    osc.PLL3.PLLN = OMV_OSC_PLL3N;
    osc.PLL3.PLLP1 = OMV_OSC_PLL3P1;
    osc.PLL3.PLLP2 = OMV_OSC_PLL3P2;
    osc.PLL3.PLLFractional = OMV_OSC_PLL3FRAC;
    #endif
    #if defined(OMV_OSC_PLL4SOURCE)
    osc.PLL4.PLLState = RCC_PLL_ON;
    osc.PLL4.PLLSource = OMV_OSC_PLL4SOURCE;
    osc.PLL4.PLLM = OMV_OSC_PLL4M;
    osc.PLL4.PLLN = OMV_OSC_PLL4N;
    osc.PLL4.PLLP1 = OMV_OSC_PLL4P1;
    osc.PLL4.PLLP2 = OMV_OSC_PLL4P2;
    osc.PLL4.PLLFractional = OMV_OSC_PLL4FRAC;
    #endif
    #if defined(OMV_OSC_LSE_STATE)
    osc.LSEState = OMV_OSC_LSE_STATE;
    osc.OscillatorType |= RCC_OSCILLATORTYPE_LSE;
    #endif
    #if defined(OMV_OSC_HSE_STATE)
    osc.HSEState = OMV_OSC_HSE_STATE;
    osc.OscillatorType |= RCC_OSCILLATORTYPE_HSE;
    #endif
    #if defined(OMV_OSC_LSI_STATE)
    osc.LSIState = OMV_OSC_LSI_STATE;
    osc.OscillatorType |= RCC_OSCILLATORTYPE_LSI;
    #endif
    #if defined(OMV_OSC_HSI_STATE)
    osc.HSIState = OMV_OSC_HSI_STATE;
    osc.OscillatorType |= RCC_OSCILLATORTYPE_HSI;
    osc.HSIDiv = OMV_OSC_HSI_DIV;
    osc.HSICalibrationValue = OMV_OSC_HSI_CAL;
    #endif
    (void) HAL_RCC_OscConfig(&osc);            // a failure leaves the log silent, nothing more
    #if defined(OMV_RCC_IC14_SOURCE)
    LL_RCC_IC14_SetSource(OMV_RCC_IC14_SOURCE);
    LL_RCC_IC14_SetDivider(OMV_RCC_IC14_CLKDIV);
    LL_RCC_IC14_Enable();
    #endif
    #endif
}

int port_uart_init(uint32_t id, uint32_t baud) {
    const stub_uart_t *u = NULL;
    for (size_t i = 0; i < STUB_UARTS_COUNT; i++) {
        if (stub_uarts[i].id == id) {
            u = &stub_uarts[i];
        }
    }
    if (u == NULL || baud == 0) {
        return -1;
    }
    uart_clock_init();
    uint64_t periph = uart_bus_clock(u->uart);
    if (periph == 0) {
        return -1;
    }
    LL_RCC_SetClockSource(u->clk);
    #if defined(STM32H7)
    // The H7 HAL's HAL_RCCEx_GetPeriphCLKFreq knows no USART, so with the kernel clock set
    // to the bus clock above, read that: APB2 for USART1/6, APB1 for the rest.
    (void) periph;
    uint32_t clk = (u->uart == USART1 || u->uart == USART6) ? HAL_RCC_GetPCLK2Freq()
                                                             : HAL_RCC_GetPCLK1Freq();
    #else
    uint32_t clk = HAL_RCCEx_GetPeriphCLKFreq(periph);
    #endif
    if (clk == 0 || clk / baud < 16 || clk / baud > 0xFFFF) {
        return -1;
    }
    gpio_clock(u->gpio);
    GPIO_InitTypeDef cfg = {
        .Pin = u->pin,
        .Mode = GPIO_MODE_AF_PP,
        .Pull = GPIO_PULLUP,
        .Speed = GPIO_SPEED_FREQ_LOW,
        .Alternate = u->alt,
    };
    HAL_GPIO_Init(u->gpio, &cfg);

    USART_TypeDef *uart = u->uart;
    uart->CR1 = 0;
    uart->CR2 = 0;
    uart->CR3 = 0;
    uart->PRESC = 0;
    uart->BRR = (clk + baud / 2) / baud;        // 8N1, oversampling 16
    uart->CR1 = USART_CR1_TE | USART_CR1_UE;
    uart_inst = uart;
    return 0;
}

void port_uart_putc(char c) {
    if (uart_inst == NULL) {
        return;
    }
    uint32_t start = HAL_GetTick();
    while (!(uart_inst->ISR & USART_ISR_TXE_TXFNF)) {
        if ((HAL_GetTick() - start) > 5) {
            return;                             // drop the byte; the RAM ring still has it
        }
    }
    uart_inst->TDR = (uint8_t) c;
}

static void uart_drain(void) {
    if (uart_inst == NULL) {
        return;
    }
    uint32_t start = HAL_GetTick();
    while (!(uart_inst->ISR & USART_ISR_TC)) {
        if ((HAL_GetTick() - start) > 5) {
            return;                             // a stuck transmitter does not hold the boot up
        }
    }
}

// ---- Watchdog ----------------------------------------------------------------

int port_wdt_start(uint32_t id, uint32_t timeout_ms) {
    if (id != STUB_WDT_IWDG_ID || timeout_ms == 0) {
        return -1;
    }
    // LSI ~32 kHz; the smallest prescaler whose 12-bit reload covers the timeout.
    static const uint32_t prescalers[] = {
        IWDG_PRESCALER_4, IWDG_PRESCALER_8, IWDG_PRESCALER_16, IWDG_PRESCALER_32,
        IWDG_PRESCALER_64, IWDG_PRESCALER_128, IWDG_PRESCALER_256,
        #ifdef IWDG_PRESCALER_1024
        IWDG_PRESCALER_1024,                // the N6's IWDG divides further than the H7's
        #endif
    };
    static const uint32_t divs[] = { 4, 8, 16, 32, 64, 128, 256, 1024 };
    uint64_t ticks = (uint64_t) timeout_ms * LSI_VALUE / 1000;
    size_t i = 0;
    while (i + 1 < sizeof(prescalers) / sizeof(prescalers[0]) && ticks / divs[i] > 4096) {
        i++;
    }
    uint32_t reload = ticks / divs[i];
    if (reload == 0) {
        reload = 1;
    }
    if (reload > 4096) {
        reload = 4096;
    }
    IWDG_HandleTypeDef h = {
        .Instance = IWDG,
        .Init = {
            .Prescaler = prescalers[i],
            .Reload = reload - 1,
            .Window = IWDG_WINDOW_DISABLE,
            #if defined(STM32N6)
            .EWI = 0,
            #endif
        },
    };
    return (HAL_IWDG_Init(&h) == HAL_OK) ? 0 : -1;
}

void port_wdt_kick(void) {
    IWDG->KR = 0xAAAAU;                     // reloads a running IWDG; one never started ignores it
}

// ---- Jump --------------------------------------------------------------------

#if defined(STM32H7)
// A buffered write's error lands at the next barrier; say which step issued it (the UART is
// still open here). Nothing after this point depends on those writes, so the boot goes on.
static void jump_step(uint32_t step) {
    static uint32_t seen = 0;
    __DSB();
    __ISB();
    for (int i = 0; i < 16; i++) {          // an error the DSB just surfaced is taken as an
        __NOP();                            // exception here, not after the compare below
    }
    __DSB();
    __ISB();
    if (flash_faults != seen) {
        seen = flash_faults;
        log_kv("stray fault at jump step", step);
        log_kv("stray fault cfsr", fault_cfsr);     // IMPRECISERR 0x400 = a buffered write's error;
        log_kv("stray fault bfar", fault_bfar);     //   PRECISERR 0x200 + BFARVALID 0x8000 = this address
        log_kv("stray fault abfsr", fault_abfsr);   //   bit0 ITCM, 1 DTCM, 2 AHBP, 3 AXIM, 4 EPPB; [9:8] AXIM type
    }
}
#else
static void jump_step(uint32_t step) {
    (void) step;
    __DSB();
}
#endif

void port_jump(uint32_t addr) {
    #if defined(STM32H7)
    jumping = true;
    #endif
    jump_step(0);
    port_flash_prog_end();
    jump_step(1);

    #if defined(STM32H7)
    // As the bootloader leaves the QSPI: the part soft-reset, the controller reset and
    // unclocked, its pins back to inputs. The firmware's driver brings it all up itself.
    qspi_flash_deinit();
    jump_step(2);
    for (size_t i = STUB_QSPI_PIN_START; i < STUB_QSPI_PIN_START + STUB_QSPI_PIN_COUNT; i++) {
        HAL_GPIO_DeInit(stub_pins[i].gpio, stub_pins[i].pin);
    }
    ARM_MPU_Disable();                      // the QSPI window guard goes with the driver,
    for (uint32_t i = 0; i < mpu_regions; i++) {    // and the bootloader's table comes back
        MPU->RNR = i;
        MPU->RBAR = mpu_saved[i][0];        // VALID clear: RNR names the region
        MPU->RASR = mpu_saved[i][1];
    }
    jump_step(3);
    #endif

    NVIC_DisableIRQ(SysTick_IRQn);
    NVIC_ClearPendingIRQ(SysTick_IRQn);
    SysTick->CTRL &= ~SysTick_CTRL_ENABLE_Msk;
    jump_step(4);

    port_led(false);
    jump_step(5);

    port_crypt_lock();                      // the firmware area's cipher is the stub's to set

    // As the bootloader leaves things: caches off, the memory map live.
    SCB_CleanDCache();
    jump_step(6);
    SCB_DisableDCache();
    SCB_DisableICache();
    __DSB();
    __ISB();

    ((void (*)(void)) (*((uint32_t *) (addr + 4))))();
    while (1) {
    }
}

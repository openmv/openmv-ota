# OpenMV boot stub -- STM32 port build rules. Included by stub/Makefile.
#
# One port, two flash models: the N6 runs from and installs into one external octal
# flash (xspi.c, the bootloader's driver), the H7 boards install into internal flash and
# read their slots off a QSPI part (qspi.c). HAL_SERIES from the board picks the set.

HAL_DIR   := $(OMV_DIR)/lib/stm32/$(HAL_SERIES)
CMSIS_DIR := $(OMV_DIR)/lib/cmsis
LDSCRIPT  := common/stub.ld.S

CFLAGS += -std=gnu11 \
          -Wall \
          -Werror \
          -Warray-bounds \
          -nostartfiles \
          -fdata-sections \
          -ffunction-sections \
          -fno-inline-small-functions \
          -mthumb \
          -mcpu=$(CPU) \
          -mtune=$(CPU) \
          -mfpu=$(FPU) \
          -mfloat-abi=hard

CFLAGS += -D$(MCU) \
          -DHSE_VALUE=$(HSE_VALUE) \
          -DUSE_FULL_LL_DRIVER \
          -DCMSIS_MCU_H='<$(MCU_LOWER).h>' \
          -DSTM32_HAL_H='<stm32$(HAL_SERIES)xx_hal.h>'

CFLAGS += -I$(OMV_DIR)/boards/$(BOARD) \
          -I$(CMSIS_DIR)/include \
          -I$(CMSIS_DIR)/include/st \
          -I$(HAL_DIR)/include \
          -I$(HAL_DIR)/include/Legacy

LDFLAGS += -mthumb \
           -mcpu=$(CPU) \
           -mfpu=$(FPU) \
           -mfloat-abi=hard \
           -mabi=aapcs-linux \
           -Wl,--print-memory-usage \
           -Wl,--gc-sections \
           -Wl,-T$(BUILD)/stub.lds \
           -Wl,-Map=$(BUILD)/stub.map

SRC_C += $(PORT_DIR)/port.c

SRC_S += common/start.s

SRC_C += $(addprefix $(HAL_DIR)/src/, \
         stm32$(HAL_SERIES)xx_hal.c \
         stm32$(HAL_SERIES)xx_hal_cortex.c \
         stm32$(HAL_SERIES)xx_hal_gpio.c \
         stm32$(HAL_SERIES)xx_hal_rcc.c \
         stm32$(HAL_SERIES)xx_hal_rcc_ex.c \
         stm32$(HAL_SERIES)xx_hal_iwdg.c \
         stm32$(HAL_SERIES)xx_ll_rcc.c \
         )

ifeq ($(HAL_SERIES),n6)
CFLAGS += -DHAL_IWDG_MODULE_ENABLED      # the N6 HAL config leaves the IWDG module out
CFLAGS += -DHAL_CRYP_MODULE_ENABLED      # ...and CRYP: SAES derives the flash key (mce.c)
CFLAGS += -DSTUB_SECURE_BOOT_FUSES       # the secure boot fuses are readable (secure_gate.c)
CFLAGS += -Ilib/aes
SRC_C += $(PORT_DIR)/xspi.c \
         $(PORT_DIR)/mce.c \
         $(PORT_DIR)/secure_gate.c \
         $(PORT_DIR)/mce_stream.c \
         lib/aes/aes128.c \
         $(HAL_DIR)/src/stm32n6xx_hal_xspi.c \
         $(HAL_DIR)/src/stm32n6xx_hal_cryp.c \
         $(HAL_DIR)/src/stm32n6xx_hal_cryp_ex.c
# BSEC, SAES and the MCE are the chip's security peripherals: reach them as the bootloader
# and the firmware do (both are built -mcmse), through their secure aliases. The rest of
# the stub keeps the addressing it has always run with.
$(BUILD)/mce.o $(BUILD)/secure_gate.o $(BUILD)/stm32n6xx_hal_cryp.o $(BUILD)/stm32n6xx_hal_cryp_ex.o: CFLAGS += -mcmse
# The bootloader's check of the stub reads the same fuses (Makefile, target boot_verify).
BOOT_VERIFY_PORT_SRC := $(PORT_DIR)/secure_gate.c
$(BUILD)/boot/secure_gate.o: CFLAGS += -mcmse
# ...and the firmware's device lockdown reads them the same way (Makefile, target lockdown).
$(BUILD)/lockdown/secure_gate.o: CFLAGS += -mcmse
endif

# A board with no stub (the OpenMV Cam M4) builds only the bootloader's DFU gate and the
# firmware's lockdown here, both reading readout protection (board.mk: STUB_RDP_GATE := 1).
ifeq ($(HAL_SERIES),f4)
ifeq ($(STUB_RDP_GATE),1)
CFLAGS += -DSTUB_SECURE_BOOT_FUSES
BOOT_VERIFY_PORT_SRC := $(PORT_DIR)/secure_gate.c
endif
endif

ifeq ($(HAL_SERIES),h7)
CFLAGS += -Ilib/aes
# A board whose bootloader checks the stub (board.mk: STUB_RDP_GATE := 1, the OpenMV H7 Plus and
# Pure Thermal) reads readout protection as its secure boot gate (secure_gate.c), here, in the
# bootloader's check of the stub and in the firmware's device lockdown.
ifeq ($(STUB_RDP_GATE),1)
CFLAGS += -DSTUB_SECURE_BOOT_FUSES
SRC_C += $(PORT_DIR)/secure_gate.c
BOOT_VERIFY_PORT_SRC := $(PORT_DIR)/secure_gate.c
# The bootloader reads the lock area at the end of its own flash sector, where a word a power
# cut tore faults its ECC: its read (secure_gate.c, port_boot_read) survives that, with the NMI
# handler the bootloader's check brings for it (the bootloader's own is ST's endless loop).
$(BUILD)/boot/%.o: CFLAGS += -DSTUB_BOOT_READ_PORT -DSTUB_GATE_IN_BOOTLOADER
BOOT_VERIFY_ENTRY := omv_ota_boot_check tud_dfu_upload_cb NMI_Handler
endif
SRC_C += $(PORT_DIR)/qspi.c \
         $(PORT_DIR)/mce_stream.c \
         lib/aes/aes128.c \
         lib/aes/flash_key.c \
         $(addprefix $(HAL_DIR)/src/, \
         stm32h7xx_hal_qspi.c \
         stm32h7xx_hal_flash.c \
         stm32h7xx_hal_flash_ex.c \
         )
endif

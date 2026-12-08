# OpenMV boot stub -- i.MX RT port build rules. Included by stub/Makefile.
#
# One flash model: the firmware and the slots share the QSPI NOR part on FlexSPI, read through
# the memory map and programmed with the chip ROM's FlexSPI NOR driver (fsl_romapi, a table of
# function pointers in the ROM) from the FCB the ROM itself booted with. The vendor headers
# come from the firmware checkout's lib/mimxrt and lib/cmsis.
HAL_DIR   := $(OMV_DIR)/lib/mimxrt/$(MCU_SERIES)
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

CFLAGS += -DCPU_$(MCU) \
          -D__FPU_PRESENT=1

CFLAGS += -I$(CMSIS_DIR)/include \
          -I$(CMSIS_DIR)/include/mimxrt \
          -I$(HAL_DIR) \
          -I$(HAL_DIR)/drivers

LDFLAGS += -mthumb \
           -mcpu=$(CPU) \
           -mfpu=$(FPU) \
           -mfloat-abi=hard \
           -mabi=aapcs-linux \
           -Wl,--print-memory-usage \
           -Wl,--gc-sections \
           -Wl,--no-warn-rwx-segment \
           -Wl,-T$(BUILD)/stub.lds \
           -Wl,-Map=$(BUILD)/stub.map

CFLAGS += -Ilib/aes
CFLAGS += -DSTUB_SECURE_BOOT_FUSES       # the secure boot fuses are readable (secure_gate.c)
SRC_C += $(PORT_DIR)/port.c \
         $(PORT_DIR)/secure_gate.c \
         $(PORT_DIR)/bee.c \
         $(PORT_DIR)/bee_stream.c \
         $(PORT_DIR)/fuse_key.c \
         $(PORT_DIR)/fuse_key_plan.c \
         lib/aes/aes128.c \
         $(HAL_DIR)/drivers/fsl_romapi.c \
         $(HAL_DIR)/drivers/fsl_trng.c \
         $(CMSIS_DIR)/src/mimxrt/system_$(MCU_SERIES).c
SRC_S += common/start.s

# The bootloader's check of the stub reads the same fuses (Makefile, target boot_verify), and
# the bootloader asks it through two hooks rather than one jump.
BOOT_VERIFY_PORT_SRC := $(PORT_DIR)/secure_gate.c
BOOT_VERIFY_ENTRY := omv_sbl_app_ok omv_sbl_command_allowed

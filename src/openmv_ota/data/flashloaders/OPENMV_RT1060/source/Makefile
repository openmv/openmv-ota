# openmv-ota: a headless build of openmv_rt_bootloader's flashloader, kept out of its tree.
# build.sh runs it from the flashloader's directory (make -C <tree>/evkbmimxrt1060_flashloader
# -f <this file>) with the settings of the tree's MCUXpresso project (.cproject): Cortex-M7,
# FPv5-D16 hard float, -Os, gnu99, newlib-nano.
#   make -f ... reloc         -> $(BUILD)/flashloader-reloc.o: every object in one relocatable
#                                object, the bl_omv_hooks.h hooks still weak
#   make -f ...               -> $(BUILD)/flashloader.elf, .bin (linked to run from DTCM)
#   CONFIG=Debug              -> the Debug configuration (DEBUG instead of NDEBUG)
#   CROSS=<prefix>            -> the toolchain (default: arm-none-eabi-)

CROSS   ?= arm-none-eabi-
CC      := $(CROSS)gcc
OBJCOPY := $(CROSS)objcopy
SIZE    := $(CROSS)size
CONFIG  ?= Release
BUILD   ?= build/$(CONFIG)

LDSCRIPT := middleware/mcu-boot/MIMXRT1062_ram_flashloader.ld

DEFINES := CPU_MIMXRT1062DVL6A CPU_MIMXRT1062DVL6A_cm7 CPU_IS_ARM_CORTEX_M7=1 \
           __SEMIHOST_HARDFAULT_DISABLE=1 MIMXRT1062 USB_STACK_BM \
           SDK_DEBUGCONSOLE=1 CR_INTEGER_PRINTF __MCUXPRESSO __USE_CMSIS __NEWLIB__ \
           $(if $(filter Debug,$(CONFIG)),DEBUG,NDEBUG)

INCDIRS := CMSIS MIMXRT1062 board component/lists component/osa device drivers \
           source source/autobaud source/bootloader source/crc source/drivers \
           source/drivers/dcp source/drivers/flexspi_nand source/drivers/flexspi_nor \
           source/drivers/flexspi source/drivers/microseconds source/drivers/nand_ecc \
           source/drivers/ocotp source/drivers/sdmmc source/drivers/semc_nand \
           source/drivers/semc_nor source/drivers/semc source/drivers/serial_nor_eeprom \
           source/drivers/trng source/drivers/usdhc source/include source/memory \
           source/memory/src source/packet source/property source/sbloader \
           source/usb/bm_composite source/utilities startup usb/device/class \
           usb/device/class/hid usb/device/include usb/device/source usb/device/source/ehci \
           usb/include usb/phy

CPU    := -mcpu=cortex-m7 -mfpu=fpv5-d16 -mfloat-abi=hard -mthumb
CFLAGS := $(CPU) -std=gnu99 -Os -g -fno-common -ffunction-sections -fdata-sections \
          -ffreestanding -fno-builtin $(addprefix -D,$(DEFINES)) $(addprefix -I,$(INCDIRS)) \
          -MMD -MP
ASFLAGS := $(CPU) -x assembler-with-cpp -D__NEWLIB__ $(addprefix -D,$(DEFINES)) $(addprefix -I,$(INCDIRS))
LDFLAGS := $(CPU) -nostdlib -specs=nano.specs -T$(LDSCRIPT) -Wl,--gc-sections \
           -Wl,--sort-section=alignment -Wl,-Map=$(BUILD)/flashloader.map -Wl,--cref

SRCS := $(shell find CMSIS MIMXRT1062 board component device drivers middleware source startup usb \
          -name '*.c' -not -path 'source/drivers/sdmmc/*' | sort)
ASMS := $(shell find CMSIS MIMXRT1062 board component device drivers middleware source startup usb -name "*.S" | sort)
OBJS := $(addprefix $(BUILD)/,$(SRCS:.c=.o) $(ASMS:.S=.o))

all: $(BUILD)/flashloader.bin

$(BUILD)/%.o: %.c
	@mkdir -p $(dir $@)
	$(CC) $(CFLAGS) -c $< -o $@

$(BUILD)/%.o: %.S
	@mkdir -p $(dir $@)
	$(CC) $(ASFLAGS) -c $< -o $@

# The linker script names MCUXpresso's libcr_newlib_none.a (its no-semihosting stubs); a GNU
# toolchain has none, and libnosys provides the same stubs, so an empty archive stands in.
$(BUILD)/lib/libcr_newlib_none.a:
	@mkdir -p $(dir $@)
	$(CROSS)ar rcs $@

$(BUILD)/flashloader.elf: $(OBJS) $(LDSCRIPT) $(BUILD)/lib/libcr_newlib_none.a
	$(CC) $(LDFLAGS) -L$(BUILD)/lib -o $@ $(OBJS)
	$(SIZE) $@

$(BUILD)/flashloader.bin: $(BUILD)/flashloader.elf
	$(OBJCOPY) -O binary $< $@

reloc: $(BUILD)/flashloader-reloc.o

$(BUILD)/flashloader-reloc.o: $(OBJS)
	$(CC) $(CPU) -nostdlib -r -o $@ $(OBJS)

clean:
	rm -rf build

-include $(OBJS:.o=.d)

.PHONY: all reloc clean

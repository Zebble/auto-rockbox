/* Code+data in 0x806000..0x807800 (the ROM's stack starts below 0x806000),
 * stack 0x807800..0x808000 (grows down from 0x808000), args/result at 0x808000. */
ENTRY(_start)
MEMORY { CODE (rwx) : ORIGIN = 0x806000, LENGTH = 0x1800 }
SECTIONS {
    .text : { KEEP(*(.entry)) *(.text*) *(.rodata*) *(.data*) } > CODE
    .bss (NOLOAD) : { *(.bss*) *(COMMON) } > CODE
    /DISCARD/ : { *(.ARM.*) *(.comment) }
}

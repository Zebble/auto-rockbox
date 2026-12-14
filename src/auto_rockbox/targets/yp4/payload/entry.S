/* SL6806 ROM RUNRAM entry (exec_ret 0x806001 64): r4 = the ROM's USB state
 * block (0x800df8; docs/yp4/hardware.md). Switch to a private stack, run
 * svc_main(caller MSP, reply buffer), publish a 64-byte reply length at
 * [r4+6] and return to the ROM. The reply buffer is the pointer at [r4+8],
 * as smtlink_dump's own SL6806 read stub uses it. */
.syntax unified
.cpu cortex-m4
.thumb
.section .entry,"ax"
.global _start
.thumb_func
_start:
    push {r4-r11, lr}
    ldr r1, =0x800df8
    cmp r4, r1
    bne 1f
    add r0, sp, #36          @ caller MSP before our push
    mov r5, sp
    ldr r2, =0x808000
    mov sp, r2
    ldr r1, [r4, #8]         @ the ROM's reply buffer
    bl svc_main
    mov sp, r5
    movs r1, #64
    strh r1, [r4, #6]
1:  pop {r4-r11, pc}
.ltorg

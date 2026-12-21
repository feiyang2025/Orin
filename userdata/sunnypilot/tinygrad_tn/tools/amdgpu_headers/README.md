# Vendored AMD GPU register headers

tinygrad's AMD backend parses these headers at runtime (`tinygrad/runtime/support/amd.py`,
`import_asic_regs` / `import_ip_offsets`) to build its register tables. Upstream they are
downloaded from the linux tree on first use, which needs network access and a cache that
does not survive a wipe. They are vendored here so the ROCm (DEV=AMD) backend works offline.

Only the files gfx11 (Phoenix / Radeon 780M) actually resolves are kept:

    include/asic_reg/gc/gc_11_0_0_offset.h
    include/asic_reg/gc/gc_11_0_0_sh_mask.h
    include/asic_reg/nbio/nbio_7_7_0_offset.h
    include/asic_reg/nbio/nbio_7_7_0_sh_mask.h
    include/sienna_cichlid_ip_offset.h

`AMDGPU_HEADERS=<path>` overrides the location; if this directory is missing, tinygrad falls
back to fetching from upstream linux master.

Note: `sienna_cichlid_ip_offset.h` must be a revision that still carries the
`<IP>_BASE__INST<n>_SEG<n>` defines (linux master does). Without them the register bases come
out empty/wrong and every kernel dispatch dies with `Cannot set regCOMPUTE_PGM_LO via pm4 packet`.
`tools/rocm_headers/soc21_enum.h` next door is the other header tinygrad parses for AMD device
init (profiling enums); it is vendored for the same offline reason.
